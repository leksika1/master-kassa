package services

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"strconv"

	"github.com/jackc/pgx/v5"
	"github.com/leksika1/master-kassa/go/internal/db"
	"github.com/leksika1/master-kassa/go/internal/domain"
	"github.com/leksika1/master-kassa/go/internal/mcp"
	"github.com/leksika1/master-kassa/go/internal/rules"
	"github.com/shopspring/decimal"
)

type Billing struct {
	Orders *Orders
	Guard  *rules.Guard
}

func CardKey(method *db.Method) string {
	if method == nil {
		return ""
	}
	digest := sha256.Sum256([]byte(method.ID))
	return hex.EncodeToString(digest[:8])
}
func Last4(method *db.Method) *string {
	if method == nil {
		return nil
	}
	return method.Last4
}

func ScheduleLink(ctx context.Context, q db.Queryer, order *db.Order, client db.Client, op *db.Operation) error {
	url := mcp.CheckoutURL(op.Result)
	if url == "" || op.Status != domain.Pending {
		return nil
	}
	version := 0
	if op.Purpose == domain.Diagnostics {
		limit, err := db.GetLimit(ctx, q, order.ID)
		if err != nil {
			return err
		}
		if limit != nil {
			version = limit.ConsentID
		}
	}
	return db.Notify(ctx, q, order.ID, client.TG, "checkout", strconv.Itoa(op.ID), db.Object{
		"url": url, "operation_id": op.ID, "purpose": op.Purpose, "amount": op.Amount.StringFixed(2), "limit_version": version,
	})
}

func (b *Billing) DiagnosticsReady(ctx context.Context, id int, action rules.HumanAction) (mcp.Object, error) {
	var consentID int
	err := b.Orders.DB.Tx(ctx, func(q pgx.Tx) error {
		order, err := b.Orders.masterOrder(ctx, q, id, action.Actor)
		if err != nil {
			return err
		}
		if order.Status != domain.Accepted {
			return FlowError("Диагностика уже оплачена.")
		}
		line, err := DiagnosticLine(ctx, q, id)
		if err != nil {
			return err
		}
		if line.ApprovalID == nil {
			approval, err := insertAction(ctx, q, id, action, domain.MasterEstimate, domain.Diagnostics, &line.Total, nil)
			if err != nil {
				return err
			}
			if _, err = q.Exec(ctx, "update estimate_lines set approval_id=$2,status='done' where id=$1", line.ID, approval); err != nil {
				return err
			}
			if _, err = q.Exec(ctx, "update work_orders set diagnostics_done_at=now() where id=$1", id); err != nil {
				return err
			}
		}
		consent, err := db.LatestPaymentConsent(ctx, q, id, domain.Diagnostics, false)
		if err != nil {
			return err
		}
		if consent == nil {
			client, err := db.GetClient(ctx, q, order.ClientID)
			if err != nil {
				return err
			}
			return db.Notify(ctx, q, id, client.TG, "diagnostics_offer", "ready", db.Object{"amount": line.Total.StringFixed(2)})
		}
		active, err := rules.HasActive(ctx, q, id, domain.Diagnostics, nil)
		if err == nil && !active {
			consentID = consent.ID
		}
		return err
	})
	if err != nil || consentID == 0 {
		return nil, err
	}
	return b.issue(ctx, id, domain.Diagnostics, consentID, "link")
}

func (b *Billing) AcceptCheckout(ctx context.Context, id int, action rules.HumanAction) (mcp.Object, error) {
	var consentID int
	err := b.Orders.DB.Tx(ctx, func(q pgx.Tx) error {
		order, _, err := b.Orders.clientOrder(ctx, q, id, action.Actor)
		if err != nil || order.Status != domain.Accepted {
			return err
		}
		line, err := DiagnosticLine(ctx, q, id)
		if err != nil {
			return err
		}
		consent, err := db.LatestPaymentConsent(ctx, q, id, domain.Diagnostics, false)
		if err != nil {
			return err
		}
		var approvalID int
		if consent != nil {
			approvalID = consent.ID
		} else {
			approvalID, err = insertAction(ctx, q, id, action, domain.ClientPayment, domain.Diagnostics, &line.Total, db.Object{"mode": "link"})
			if err != nil {
				return err
			}
			action.Event += ":invoice"
			if _, err = insertAction(ctx, q, id, action, domain.ClientPayment, domain.Final, nil, db.Object{"mode": "invoice", "standing": true}); err != nil {
				return err
			}
		}
		if line.ApprovalID != nil {
			consentID = approvalID
		}
		return nil
	})
	if err != nil || consentID == 0 {
		return nil, err
	}
	return b.issue(ctx, id, domain.Diagnostics, consentID, "link")
}

const LimitOutdated = FlowError("Настройки лимита уже изменились. Используйте новые кнопки.")

func limitEditable(order *db.Order) error {
	if order.Status == domain.Done || order.Status == domain.Paid || order.Status == domain.Closed {
		return FlowError("Для этого заказа лимит больше нельзя изменить.")
	}
	return nil
}
func (b *Billing) LimitVersion(ctx context.Context, id int, actor int64) (int, error) {
	var version int
	err := b.Orders.DB.Tx(ctx, func(q pgx.Tx) error {
		order, _, err := b.Orders.clientOrder(ctx, q, id, actor)
		if err != nil {
			return err
		}
		if err = limitEditable(order); err != nil {
			return err
		}
		limit, err := db.GetLimit(ctx, q, id)
		if limit != nil {
			version = limit.ConsentID
		}
		return err
	})
	return version, err
}
func (b *Billing) SetLimit(ctx context.Context, id int, action rules.HumanAction, amount decimal.Decimal, unlimited bool, version int, prompt *int64) error {
	if !amount.IsZero() && (unlimited || !domain.ValidMoney(amount)) {
		return FlowError("Введите неотрицательную сумму с точностью до копеек.")
	}
	return b.Orders.DB.Tx(ctx, func(q pgx.Tx) error {
		order, _, err := b.Orders.clientOrder(ctx, q, id, action.Actor)
		if err != nil {
			return err
		}
		if err = limitEditable(order); err != nil {
			return err
		}
		existing, err := db.EventApproval(ctx, q, id, domain.ClientLimit, action.Event)
		if err != nil || existing != nil {
			return err
		}
		limit, err := db.GetLimit(ctx, q, id)
		if err != nil {
			return err
		}
		actualVersion := 0
		if limit != nil {
			actualVersion = limit.ConsentID
		}
		if actualVersion != version {
			return LimitOutdated
		}
		details := db.Object{"unlimited": unlimited}
		if prompt != nil {
			details["prompt_id"], details["limit_version"] = *prompt, version
		}
		approval, err := insertAction(ctx, q, id, action, domain.ClientLimit, domain.Extra, &amount, details)
		if err != nil {
			return err
		}
		_, err = q.Exec(ctx, `insert into client_limits(work_order_id,amount,consent_id,unlimited) values($1,$2,$3,$4)
   on conflict(work_order_id) do update set amount=excluded.amount,consent_id=excluded.consent_id,unlimited=excluded.unlimited`, id, amount, approval, unlimited)
		return err
	})
}

func (b *Billing) FinishWork(ctx context.Context, id int, action rules.HumanAction) (mcp.Object, error) {
	var consentID int
	err := b.Orders.DB.Tx(ctx, func(q pgx.Tx) error {
		order, err := b.Orders.masterOrder(ctx, q, id, action.Actor)
		if err != nil {
			return err
		}
		if order.Status != domain.InProgress && order.Status != domain.Done {
			return FlowError("Сначала подтвердите смету и начните работы.")
		}
		lines, err := BaseLines(ctx, q, order)
		if err != nil {
			return err
		}
		if len(lines) == 0 {
			return FlowError("У заказа нет подтверждённой сметы.")
		}
		if order.Status == domain.InProgress {
			if _, err = q.Exec(ctx, "update work_orders set status='done',done_at=now() where id=$1", id); err != nil {
				return err
			}
			if _, err = q.Exec(ctx, `update estimate_lines set status='done' where work_order_id=$1 and revision=$2 and kind='base' and status in ('approved','done')`, id, order.Revision); err != nil {
				return err
			}
		}
		active, err := rules.HasActive(ctx, q, id, domain.Final, nil)
		if err != nil || active {
			return err
		}
		client, err := db.GetClient(ctx, q, order.ClientID)
		if err != nil {
			return err
		}
		method, err := db.GetMethod(ctx, q, client.ID)
		if err != nil {
			return err
		}
		consent, err := db.LatestPaymentConsent(ctx, q, id, domain.Final, true)
		if err != nil {
			return err
		}
		if method != nil || consent == nil {
			return db.Notify(ctx, q, id, client.TG, "final_offer", "initial", db.Object{
				"amount": domain.Total(db.Snapshots(lines)).StringFixed(2), "last4": Last4(method), "card": CardKey(method),
			})
		}
		consentID = consent.ID
		return nil
	})
	if err != nil || consentID == 0 {
		return nil, err
	}
	return b.issue(ctx, id, domain.Final, consentID, "invoice")
}

func (b *Billing) ChooseCheckout(ctx context.Context, id int, action rules.HumanAction, purpose, mode, card string, retry *int) (mcp.Object, error) {
	var approvalID int
	err := b.Orders.DB.Tx(ctx, func(q pgx.Tx) error {
		order, client, err := b.Orders.clientOrder(ctx, q, id, action.Actor)
		if err != nil {
			return err
		}
		existing, err := db.EventApproval(ctx, q, id, domain.ClientPayment, action.Event)
		if err != nil {
			return err
		}
		if existing != nil {
			if existing.Purpose != purpose || existing.Details["mode"] != mode {
				return FlowError("Подтверждение относится к другой операции.")
			}
			approvalID = existing.ID
			return nil
		}
		if mode != "link" && mode != "card" && mode != "invoice" {
			return FlowError("Неизвестный способ оплаты.")
		}
		var lines []db.EstimateLine
		switch {
		case purpose == domain.Diagnostics && mode == "link" && order.Status == domain.Accepted:
			line, err := DiagnosticLine(ctx, q, id)
			if err != nil {
				return err
			}
			lines = []db.EstimateLine{line}
		case purpose == domain.Final && order.Status == domain.Done:
			lines, err = BaseLines(ctx, q, order)
			if err != nil {
				return err
			}
		default:
			return FlowError("Эта оплата сейчас недоступна.")
		}
		if len(lines) == 0 || lines[0].ApprovalID == nil {
			return FlowError("Мастер ещё не отметил работы выполненными.")
		}
		if retry != nil {
			previous, err := db.GetPayment(ctx, q, *retry)
			if err != nil {
				return err
			}
			if previous == nil || previous.OrderID != id || previous.Purpose != purpose || previous.Status != domain.Canceled {
				return FlowError("Предыдущий платёж ещё не отменён.")
			}
		} else if purpose == domain.Diagnostics {
			return FlowError("Повтор оплаты доступен после отмены предыдущего платежа.")
		}
		active, err := rules.HasActive(ctx, q, id, purpose, nil)
		if err != nil {
			return err
		}
		if active {
			return rules.Violation("active")
		}
		details := db.Object{"mode": mode, "master_approval_id": *lines[0].ApprovalID, "payment_method_id": nil}
		if mode == "card" {
			method, err := db.GetMethod(ctx, q, client.ID)
			if err != nil {
				return err
			}
			if method == nil || CardKey(method) != card {
				return FlowError("Карта изменилась. Выберите оплату по ссылке.")
			}
			details["payment_method_id"] = method.ID
		}
		amount := domain.Total(db.Snapshots(lines))
		approvalID, err = insertAction(ctx, q, id, action, domain.ClientPayment, purpose, &amount, details)
		return err
	})
	if err != nil {
		return nil, err
	}
	return b.issue(ctx, id, purpose, approvalID, mode)
}

func (b *Billing) FakePay(ctx context.Context, id int, actor int64, operationID int, provider *mcp.Fake) error {
	var external string
	err := b.Orders.DB.Tx(ctx, func(q pgx.Tx) error {
		if _, _, err := b.Orders.clientOrder(ctx, q, id, actor); err != nil {
			return err
		}
		op, err := db.GetPayment(ctx, q, operationID)
		if err != nil {
			return err
		}
		if op == nil || op.OrderID != id || op.Result == nil {
			return FlowError("Платёжная ссылка недоступна.")
		}
		external = op.InvoiceID
		if external == "" {
			external = op.PaymentID
		}
		return nil
	})
	if err != nil {
		return err
	}
	if _, err = provider.Pay(external, true); err != nil {
		return FlowError("Платёжная ссылка больше не действует.")
	}
	return nil
}
func (b *Billing) issue(ctx context.Context, id int, purpose string, approval int, mode string) (mcp.Object, error) {
	var charge rules.Charge
	err := b.Orders.DB.Tx(ctx, func(q pgx.Tx) error {
		order, err := db.LockOrder(ctx, q, id)
		if err != nil {
			return err
		}
		if order == nil {
			return rules.Violation("order")
		}
		client, err := db.GetClient(ctx, q, order.ClientID)
		if err != nil {
			return err
		}
		var lines []db.EstimateLine
		if purpose == domain.Diagnostics {
			line, err := DiagnosticLine(ctx, q, id)
			if err != nil {
				return err
			}
			lines = []db.EstimateLine{line}
		} else {
			lines, err = BaseLines(ctx, q, order)
			if err != nil {
				return err
			}
		}
		if len(lines) == 0 || lines[0].ApprovalID == nil {
			return rules.Violation("work")
		}
		snapshots := db.Snapshots(lines)
		receipt, err := domain.BuildReceipt(snapshots, client.Contact, order.Tax)
		if err != nil {
			return rules.Violation("receipt")
		}
		charge = rules.Charge{OrderID: id, ApprovalID: approval, MasterID: *lines[0].ApprovalID, Purpose: purpose, Mode: mode, Amount: domain.Total(snapshots), Receipt: receipt}
		return nil
	})
	if err != nil {
		return nil, err
	}
	create := b.Guard.CreatePayment
	if mode == "invoice" {
		create = b.Guard.CreateInvoice
	}
	result, err := create(ctx, charge)
	if err != nil {
		return nil, err
	}
	status, _ := mcp.PaymentStatus(result)
	if mode == "invoice" {
		status, _ = mcp.InvoiceStatus(result)
	}
	if status != domain.Pending {
		return result, nil
	}
	err = b.Orders.DB.Tx(ctx, func(q pgx.Tx) error {
		order, err := db.LockOrder(ctx, q, id)
		if err != nil {
			return err
		}
		client, err := db.GetClient(ctx, q, order.ClientID)
		if err != nil {
			return err
		}
		op, err := db.ByApproval(ctx, q, id, purpose, approval)
		if err != nil {
			return err
		}
		return ScheduleLink(ctx, q, order, client, op)
	})
	return result, err
}
