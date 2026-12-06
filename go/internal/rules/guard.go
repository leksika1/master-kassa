package rules

import (
	"context"
	"errors"
	"fmt"
	"reflect"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"github.com/leksika1/master-kassa/go/internal/db"
	"github.com/leksika1/master-kassa/go/internal/domain"
	"github.com/leksika1/master-kassa/go/internal/mcp"
	"github.com/shopspring/decimal"
)

type Violation string

func (v Violation) Error() string { return messages[v] }

var messages = map[Violation]string{
	"not_sent":               "Запрос не был отправлен в ЮKassa. Можно повторить действие.",
	"order":                  "Заказ не найден или уже закрыт.",
	"amount":                 "Сумма отличается от подтверждённой.",
	"receipt":                "Проверьте контакт, позиции и итог чека.",
	"master":                 "Нужно подтверждение мастера по этой смете.",
	"client":                 "Нужно действующее согласие клиента на этот способ оплаты.",
	"work":                   "Сначала мастер должен отметить работы выполненными.",
	"active":                 "По этим работам уже есть оплата или действующая ссылка.",
	"limit":                  "Для допработ недостаточно остатка лимита или согласие устарело.",
	"owner":                  "Нужно действующее подтверждение владельца на возврат.",
	"refund_payment":         "Возврат возможен по успешному платежу этого заказа.",
	"refund_balance":         "Сумма превышает доступный остаток для возврата.",
	"refund_lines":           "По одной из выбранных позиций уже проведён или зарезервирован возврат.",
	"refund_read":            "Не удалось проверить историю возвратов.",
	"refund_external_review": "Владелец должен сверить позиции внешнего возврата, прежде чем оформлять новый.",
	"mode":                   "Этот способ оплаты недоступен для операции.",
	"in_flight":              "Запрос уже отправляется. Подождите немного.",
	"unknown":                "ЮKassa не подтвердила результат операции. Нужна сверка с мастером.",
}

type HumanAction struct {
	Actor, MessageID int64
	Event, Text      string
}

func Approval(order int, action HumanAction, kind, purpose string, amount *decimal.Decimal, details db.Object) (db.Approval, error) {
	if action.Actor <= 0 || action.MessageID <= 0 || action.Event == "" || strings.TrimSpace(action.Text) == "" {
		return db.Approval{}, errors.New("Не удалось записать подтверждение.")
	}
	return db.Approval{OrderID: order, Type: kind, Purpose: purpose, Amount: amount, Actor: action.Actor, MessageID: action.MessageID, Event: action.Event, Text: action.Text, Details: details}, nil
}
func recorded(a *db.Approval, o *db.Order, now time.Time) bool {
	return a != nil && a.OrderID == o.ID && a.Actor > 0 && a.MessageID > 0 && strings.TrimSpace(a.Text) != "" &&
		!a.Created.After(now) && (a.Expires == nil || now.Before(*a.Expires))
}
func equalAmount(a *decimal.Decimal, b decimal.Decimal) bool { return a != nil && a.Equal(b) }
func detailID(a *db.Approval, key string, id int) bool {
	value, ok := domain.Int(a.Details[key])
	return ok && value == id
}

type Charge struct {
	OrderID, ApprovalID, MasterID int
	Purpose, Mode                 string
	Amount                        decimal.Decimal
	Receipt                       domain.Receipt
}
type Refund struct {
	OrderID, ApprovalID, PaymentOpID int
	Amount                           decimal.Decimal
	Receipt                          domain.Receipt
}
type command struct {
	Charge
	PaymentOpID int
}

type Guard struct {
	DB        *db.Store
	transport mcp.Transport
	returnURL string
	args      mcp.Arguments
}

func New(store *db.Store, transport mcp.Transport, returnURL string, args mcp.Arguments) *Guard {
	return &Guard{DB: store, transport: transport, returnURL: returnURL, args: args}
}
func (g *Guard) Read(ctx context.Context, tool string, args mcp.Object, order *int) (mcp.Object, error) {
	return g.read(ctx, g.DB, tool, args, order)
}
func (g *Guard) read(ctx context.Context, q db.Queryer, tool string, args mcp.Object, order *int) (mcp.Object, error) {
	allowed := mcp.IsRead(tool)
	reason := "read"
	if !allowed {
		reason = "mode"
	}
	if err := db.Audit(ctx, q, tool, order, allowed, reason); err != nil {
		return nil, err
	}
	if !allowed {
		return nil, Violation("mode")
	}
	result, err := g.transport.Request(ctx, tool, args)
	if err != nil {
		return nil, err
	}
	return result, mcp.ValidateRead(tool, result)
}
func (g *Guard) CreatePayment(ctx context.Context, c Charge) (mcp.Object, error) {
	return g.execute(ctx, "create_payment", command{Charge: c})
}
func (g *Guard) CreateInvoice(ctx context.Context, c Charge) (mcp.Object, error) {
	return g.execute(ctx, "create_invoice", command{Charge: c})
}
func (g *Guard) CreateRefund(ctx context.Context, c Refund) (mcp.Object, error) {
	return g.execute(ctx, "create_refund", command{Charge: Charge{OrderID: c.OrderID, ApprovalID: c.ApprovalID, Purpose: domain.Refund, Amount: c.Amount, Receipt: c.Receipt}, PaymentOpID: c.PaymentOpID})
}

func (g *Guard) execute(ctx context.Context, tool string, c command) (mcp.Object, error) {
	refund := tool == "create_refund"
	var op *db.Operation
	var args mcp.Object
	var denial Violation
	err := g.DB.Tx(ctx, func(tx pgx.Tx) error {
		order, err := db.LockOrder(ctx, tx, c.OrderID)
		if err != nil {
			return err
		}
		if order != nil && validMode(tool, c.Charge) {
			op, err = db.ByApproval(ctx, tx, c.OrderID, c.Purpose, c.ApprovalID)
			if err != nil {
				return err
			}
		}
		denial = validate(order, tool, c, op)
		if denial == "" && (op == nil || op.Status == domain.NotSent) {
			prior := op
			key := uuid.NewString()
			var limit *int
			if refund {
				args, err = g.reserveRefund(ctx, tx, order, c, key)
			} else {
				args, limit, err = g.reserveCharge(ctx, tx, order, c.Charge, key)
			}
			if err != nil && !errors.As(err, &denial) {
				return err
			}
			if denial == "" {
				op, err = reserve(ctx, tx, c, prior, key, limit)
				if err != nil {
					return err
				}
			}
		}
		if denial != "" {
			return db.Audit(ctx, tx, tool, &c.OrderID, false, string(denial))
		}
		reason := "duplicate"
		if args != nil {
			reason = "reserved"
		}
		return db.Audit(ctx, tx, tool, &c.OrderID, true, reason)
	})
	if err != nil {
		return nil, err
	}
	if denial != "" {
		return nil, denial
	}
	if args == nil {
		return g.storedResult(ctx, op)
	}

	raw, providerErr := g.transport.Request(ctx, tool, args)
	var result mcp.Object
	if providerErr == nil {
		result, providerErr = mcp.WriteResult(tool, raw, op.Amount, op.Mode)
		if providerErr == nil && refund && result["payment_id"] != args["payment_id"] {
			providerErr = mcp.ErrResponse
		}
	}

	// Persist the provider outcome even if the update or process context was canceled.
	cleanup, cancel := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Second)
	defer cancel()
	outcome := domain.Unknown
	if errors.Is(providerErr, mcp.ErrNotSent) && raw == nil {
		outcome = domain.NotSent
	}
	err = g.DB.Tx(cleanup, func(tx pgx.Tx) error {
		if _, err := db.LockOrder(cleanup, tx, c.OrderID); err != nil {
			return err
		}
		current, err := db.ByApproval(cleanup, tx, c.OrderID, c.Purpose, c.ApprovalID)
		if err != nil {
			return err
		}
		if current == nil || current.Key != op.Key || current.Status != domain.Reserved {
			if current != nil && current.Key == op.Key {
				result = current.Result
			} else {
				result = nil
			}
			if providerErr == nil && result == nil {
				return Violation("unknown")
			}
			if providerErr != nil {
				return db.Audit(cleanup, tx, tool, &c.OrderID, false, "provider_"+outcome)
			}
			return nil
		}
		if providerErr != nil {
			if refund {
				_, err = tx.Exec(cleanup, "update refund_ops set status=$2 where id=$1", current.ID, outcome)
			} else {
				candidate, _ := mcp.ObjectID(raw["id"])
				_, err = tx.Exec(cleanup, "update payment_ops set status=$2,candidate_provider_id=nullif($3,'') where id=$1", current.ID, outcome, candidate)
			}
			if err != nil {
				return err
			}
			return db.Audit(cleanup, tx, tool, &c.OrderID, false, "provider_"+outcome)
		}
		switch tool {
		case "create_refund":
			status, _ := mcp.RefundStatus(result)
			_, err = tx.Exec(cleanup, "update refund_ops set refund_id=$2,result=$3,status=$4 where id=$1", current.ID, result["id"], result, status)
		case "create_invoice":
			_, err = tx.Exec(cleanup, "update payment_ops set invoice_id=$2,result=$3,status='pending' where id=$1", current.ID, result["id"], result)
		case "create_payment":
			_, err = tx.Exec(cleanup, "update payment_ops set payment_id=$2,result=$3,status='pending' where id=$1", current.ID, result["id"], result)
		}
		return err
	})
	if err != nil {
		return nil, err
	}
	if providerErr != nil {
		return nil, Violation(outcome)
	}
	return result, nil
}

func validMode(tool string, c Charge) bool {
	if tool == "create_refund" {
		return true
	}
	return (c.Purpose == domain.Diagnostics || c.Purpose == domain.Final || c.Purpose == domain.Extra) &&
		(c.Mode == "link" || c.Mode == "card" || c.Mode == "invoice") && ((tool == "create_invoice") == (c.Mode == "invoice")) &&
		(c.Purpose != domain.Diagnostics || c.Mode == "link") && (c.Purpose != domain.Extra || c.Mode != "invoice")
}
func validate(order *db.Order, tool string, c command, op *db.Operation) Violation {
	switch {
	case order == nil:
		return "order"
	case !validMode(tool, c.Charge):
		return "mode"
	case !domain.ValidMoney(c.Amount):
		return "amount"
	case c.Receipt.Check(c.Amount) != nil:
		return "receipt"
	case op == nil:
		return ""
	case !op.Amount.Equal(c.Amount) || !reflect.DeepEqual(op.Receipt, c.Receipt):
		return "amount"
	case tool == "create_refund" && op.PaymentOpID != c.PaymentOpID:
		return "refund_payment"
	case tool != "create_refund" && (op.Mode != c.Mode || op.MasterID != c.MasterID):
		return "mode"
	default:
		return ""
	}
}

func reserve(ctx context.Context, tx pgx.Tx, c command, prior *db.Operation, key string, limit *int) (*db.Operation, error) {
	_, table, _ := db.OperationTable(c.Purpose)
	var err error
	if prior != nil {
		if c.Purpose == domain.Refund {
			_, err = tx.Exec(ctx, "update refund_ops set idempotency_key=$2,created_at=now(),status='reserved' where id=$1", prior.ID, key)
		} else {
			_, err = tx.Exec(ctx, "update payment_ops set idempotency_key=$2,created_at=now(),status='reserved',limit_consent_id=$3 where id=$1", prior.ID, key, limit)
		}
	} else {
		columns := "work_order_id,purpose,approval_id,amount,receipt,idempotency_key,status,created_at"
		values := "$1,$2,$3,$4,$5,$6,'reserved',now()"
		args := []any{c.OrderID, c.Purpose, c.ApprovalID, c.Amount, c.Receipt, key}
		if c.Purpose == domain.Refund {
			columns += ",payment_op_id"
			values += ",$7"
			args = append(args, c.PaymentOpID)
		} else {
			columns += ",master_approval_id,mode,limit_consent_id"
			values += ",$7,$8,$9"
			args = append(args, c.MasterID, c.Mode, limit)
		}
		_, err = tx.Exec(ctx, "insert into "+table+"("+columns+") values("+values+")", args...)
	}
	if err != nil {
		return nil, err
	}
	return db.ByApproval(ctx, tx, c.OrderID, c.Purpose, c.ApprovalID)
}

func (g *Guard) storedResult(ctx context.Context, op *db.Operation) (mcp.Object, error) {
	for range 20 {
		if op.Result != nil {
			return op.Result, nil
		}
		if op.Status == domain.NotSent || op.Status == domain.Unknown {
			return nil, Violation(op.Status)
		}
		timer := time.NewTimer(50 * time.Millisecond)
		select {
		case <-ctx.Done():
			timer.Stop()
			return nil, ctx.Err()
		case <-timer.C:
		}
		next, err := db.ByApproval(ctx, g.DB, op.OrderID, op.Purpose, op.ApprovalID)
		if err != nil {
			return nil, err
		}
		if next == nil {
			return nil, Violation("unknown")
		}
		op = next
	}
	return nil, Violation("in_flight")
}

func HasActive(ctx context.Context, q db.Queryer, order int, purpose string, master *int) (bool, error) {
	var active bool
	err := q.QueryRow(ctx, `select exists(select 1 from payment_ops where work_order_id=$1 and purpose=$2
 and status in ('reserved','unknown','pending','succeeded') and ($3::int is null or master_approval_id=$3))`, order, purpose, master).Scan(&active)
	return active, err
}

func (g *Guard) reserveCharge(ctx context.Context, q db.Queryer, order *db.Order, c Charge, key string) (mcp.Object, *int, error) {
	if order.Status == domain.Closed {
		return nil, nil, Violation("order")
	}
	business, err := db.GetBusiness(ctx, q, order.BusinessID)
	if err != nil {
		return nil, nil, err
	}
	client, err := db.GetClient(ctx, q, order.ClientID)
	if err != nil {
		return nil, nil, err
	}
	master, err := db.GetApproval(ctx, q, c.MasterID)
	if err != nil {
		return nil, nil, err
	}
	consent, err := db.GetApproval(ctx, q, c.ApprovalID)
	if err != nil {
		return nil, nil, err
	}
	now := time.Now().UTC()
	if !recorded(master, order, now) || master.Type != domain.MasterEstimate || master.Purpose != c.Purpose ||
		master.Actor != order.Master || !slices.Contains(business.Masters, master.Actor) {
		return nil, nil, Violation("master")
	}
	if !equalAmount(master.Amount, c.Amount) {
		return nil, nil, Violation("amount")
	}
	if err := completedReceipt(ctx, q, order, client.Contact, c); err != nil {
		return nil, nil, err
	}
	if !recorded(consent, order, now) || client.TG == nil || consent.Actor != *client.TG {
		return nil, nil, Violation("client")
	}
	return g.chargeArguments(ctx, q, order, client, c, key, now, master, consent)
}

func (g *Guard) chargeArguments(ctx context.Context, q db.Queryer, order *db.Order, client db.Client, c Charge, key string, now time.Time, approval, consent *db.Approval) (mcp.Object, *int, error) {
	var limit, activeMaster *int
	if c.Purpose == domain.Extra {
		activeMaster = &c.MasterID
	}
	if c.Purpose == domain.Extra && consent.Type == domain.ClientLimit {
		id, err := checkLimit(ctx, q, order, c, consent)
		if err != nil {
			return nil, nil, err
		}
		limit = &id
	} else {
		kind := domain.ClientPayment
		if c.Purpose == domain.Extra {
			kind = domain.ClientExtra
		}
		standing := c.Mode == "invoice" && c.Purpose == domain.Final && consent.Details["standing"] == true && consent.Amount == nil
		if consent.Type != kind || consent.Purpose != c.Purpose || consent.Details["mode"] != c.Mode ||
			(!standing && (!equalAmount(consent.Amount, c.Amount) || (c.Purpose != domain.Diagnostics && !detailID(consent, "master_approval_id", c.MasterID)))) {
			return nil, nil, Violation("client")
		}
	}
	active, err := HasActive(ctx, q, order.ID, c.Purpose, activeMaster)
	if err != nil {
		return nil, nil, err
	}
	if active {
		return nil, nil, Violation("active")
	}
	labels := map[string]string{domain.Diagnostics: "диагностика", domain.Final: "ремонт", domain.Extra: "допработы"}
	args := mcp.Object{"amount": domain.AmountOf(c.Amount), "receipt": c.Receipt,
		"description": fmt.Sprintf("Заказ №%d · %s%s", order.ID, labels[c.Purpose], mcp.Reference(key)),
		"metadata":    mcp.Object{"operation_key": key, "work_order_id": strconv.Itoa(order.ID)}}
	if c.Mode == "invoice" {
		args["cart"], args["delivery_method"], args["locale"] = c.Receipt.Cart(), "self", "ru_RU"
		args["expires_at"] = now.AddDate(0, 0, 3).Format("2006-01-02T15:04:05-07:00")
		return g.args.Build("create_invoice", args), limit, nil
	}
	args["capture"] = true
	if c.Mode == "card" {
		method, err := db.GetMethod(ctx, q, client.ID)
		if err != nil {
			return nil, nil, err
		}
		if method == nil || method.ID != consent.Details["payment_method_id"] {
			return nil, nil, Violation("client")
		}
		args["payment_method_id"] = method.ID
	} else {
		args["confirmation"] = mcp.Object{"type": "redirect", "return_url": g.returnURL}
		if c.Purpose == domain.Diagnostics || c.Purpose == domain.Extra {
			args["save_payment_method"] = "optional"
		}
		if c.Purpose == domain.Extra {
			if draftID, ok := domain.Int(approval.Details["draft_id"]); ok {
				reservation, err := db.EventApproval(ctx, q, order.ID, domain.ClientLimit, "extra-limit:"+strconv.Itoa(draftID))
				if err != nil {
					return nil, nil, err
				}
				if reservation != nil && equalAmount(reservation.Amount, c.Amount) && detailID(reservation, "master_approval_id", c.MasterID) {
					if consentID, ok := domain.Int(reservation.Details["limit_consent_id"]); ok {
						limit = &consentID
					}
				}
			}
		}
	}
	return g.args.Build("create_payment", args), limit, nil
}

func completedReceipt(ctx context.Context, q db.Queryer, order *db.Order, contact domain.Contact, c Charge) error {
	if c.Purpose == domain.Diagnostics && order.Diagnosed == nil || c.Purpose == domain.Final && (order.Status != domain.Done || order.Done == nil) {
		return Violation("work")
	}
	rows, err := db.Lines(ctx, q, order.ID, "approval_id=$2", c.MasterID)
	if err != nil {
		return err
	}
	if len(rows) == 0 {
		return Violation("work")
	}
	kind := "base"
	if c.Purpose == domain.Extra {
		kind = "extra"
	}
	for _, row := range rows {
		if row.Status != domain.Done || row.Kind != kind {
			return Violation("work")
		}
	}
	lines := db.Snapshots(rows)
	if !domain.Total(lines).Equal(c.Amount) {
		return Violation("amount")
	}
	receipt, err := domain.BuildReceipt(lines, contact, order.Tax)
	if err != nil || !reflect.DeepEqual(receipt, c.Receipt) {
		return Violation("receipt")
	}
	return nil
}
func checkLimit(ctx context.Context, q db.Queryer, order *db.Order, c Charge, consent *db.Approval) (int, error) {
	limit, err := db.GetLimit(ctx, q, order.ID)
	if err != nil {
		return 0, err
	}
	if limit == nil || c.Mode != "card" {
		return 0, Violation("limit")
	}
	grant, err := db.GetApproval(ctx, q, limit.ConsentID)
	if err != nil {
		return 0, err
	}
	if !recorded(grant, order, time.Now()) || grant.Type != domain.ClientLimit || grant.Purpose != domain.Extra || consent.Purpose != domain.Extra ||
		grant.Actor != consent.Actor || !equalAmount(grant.Amount, limit.Amount) || limit.Unlimited != (grant.Details["unlimited"] == true) ||
		consent.ID == grant.ID || !detailID(consent, "limit_consent_id", grant.ID) || !detailID(consent, "master_approval_id", c.MasterID) ||
		!equalAmount(consent.Amount, c.Amount) {
		return 0, Violation("limit")
	}
	var used decimal.Decimal
	err = q.QueryRow(ctx, `select coalesce(sum(amount),0) from (
 select max(amount) amount from (
  select (details->>'master_approval_id')::int master_id,amount from approvals
  where work_order_id=$1 and purpose='extra' and type='client_limit' and event_key like 'extra-limit:%'
  and details->>'limit_consent_id' is not null
  union all
  select master_approval_id,amount from payment_ops where work_order_id=$1 and purpose='extra'
  and limit_consent_id is not null and status in ('reserved','unknown','pending','succeeded')
 ) entries where master_id<>$2 group by master_id
 ) commitments`, order.ID, c.MasterID).Scan(&used)
	if err != nil {
		return 0, err
	}
	if !limit.Unlimited && c.Amount.GreaterThan(limit.Amount.Sub(used)) {
		return 0, Violation("limit")
	}
	return grant.ID, nil
}
