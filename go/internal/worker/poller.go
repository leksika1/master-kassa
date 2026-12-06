package worker

import (
	"context"
	"fmt"
	"log/slog"
	"slices"
	"sync"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/leksika1/master-kassa/go/internal/db"
	"github.com/leksika1/master-kassa/go/internal/domain"
	"github.com/leksika1/master-kassa/go/internal/mcp"
	"github.com/leksika1/master-kassa/go/internal/rules"
	"github.com/leksika1/master-kassa/go/internal/services"
)

const reservationTimeout = 10 * time.Minute

type Poller struct {
	DB                      *db.Store
	Guard                   *rules.Guard
	BusinessID              int
	Interval, ReminderAfter time.Duration
	handlers                []tickHandler
	periodic                []periodicHandler
	PaymentFailed           func(context.Context, pgx.Tx, db.Order, db.Client, db.Operation) (bool, error)
	PaymentSucceeded        func(context.Context, pgx.Tx, db.Client, db.Operation, mcp.Object) error
	PaymentReceipt          func(context.Context, pgx.Tx, db.Order, db.Client, db.Operation) (bool, error)
	Observe                 func(*db.Operation, string, mcp.Object, mcp.Object)
}

func (p *Poller) Run(ctx context.Context) {
	var tasks sync.WaitGroup
	for _, handler := range p.periodic {
		tasks.Go(func() {
			runInterval(ctx, handler.interval, func() { handler.run(ctx) })
		})
	}
	defer tasks.Wait()
	runInterval(ctx, p.Interval, func() { p.Tick(ctx) })
}

func runInterval(ctx context.Context, interval time.Duration, tick func()) {
	for ctx.Err() == nil {
		tick()
		timer := time.NewTimer(interval)
		select {
		case <-ctx.Done():
			timer.Stop()
			return
		case <-timer.C:
		}
	}
}

type tickHandler struct {
	name string
	tick func(context.Context) error
}

func (h tickHandler) run(ctx context.Context) {
	if err := h.tick(ctx); err != nil && ctx.Err() == nil {
		slog.Error("poll_handler_failed", "handler", h.name, "type", fmt.Sprintf("%T", err))
	}
}

type periodicHandler struct {
	tickHandler
	interval time.Duration
}

func (p *Poller) OnTick(name string, tick func(context.Context) error) {
	p.handlers = append(p.handlers, tickHandler{name, tick})
}
func (p *Poller) RegisterPeriodic(name string, interval time.Duration, tick func(context.Context) error) {
	p.periodic = append(p.periodic, periodicHandler{tickHandler{name, tick}, interval})
}
func (p *Poller) Tick(ctx context.Context) {
	handlers := []tickHandler{{"payments", p.payments}}
	if !slices.ContainsFunc(p.handlers, func(h tickHandler) bool { return h.name == "refunds" }) {
		handlers = append(handlers, tickHandler{"refunds", p.refunds})
	}
	for _, handler := range append(handlers, p.handlers...) {
		handler.run(ctx)
	}
}
func (p *Poller) payments(ctx context.Context) error {
	rows, err := p.DB.Query(ctx, "select "+db.PaymentColumns+` from payment_ops p
  where exists(select 1 from work_orders w where w.id=p.work_order_id and w.business_id=$1)
  and status in ('pending','reserved','unknown','succeeded')
  and (reconciled_at is null or receipt_status is null or receipt_status not in ('succeeded','canceled')) order by id`, p.BusinessID)
	ops, err := db.All(rows, err, db.ScanPayment)
	if err != nil {
		return err
	}
	p.process(ctx, "PaymentOp", ops, func(ctx context.Context, o db.Operation) error { return p.payment(ctx, o, nil) })
	return nil
}
func (p *Poller) process(ctx context.Context, model string, ops []db.Operation, fn func(context.Context, db.Operation) error) {
	for _, op := range ops {
		if ctx.Err() != nil {
			return
		}
		if err := fn(ctx, op); err != nil && ctx.Err() == nil {
			slog.Warn("poll_result_unavailable", "model", model, "id", op.ID, "type", fmt.Sprintf("%T", err))
		}
	}
}

func (p *Poller) get(ctx context.Context, tool, id string, order int) (mcp.Object, error) {
	return p.Guard.Read(ctx, tool, mcp.Object{"id": id}, &order)
}
func verify(data mcp.Object, id string, op db.Operation, invoice bool) (string, error) {
	if mcp.MoneyObject(data) != nil || data["id"] != id {
		return "", mcp.ErrResponse
	}
	amount, err := domain.ParseAmount(data["amount"])
	if err != nil || !amount.Equal(op.Amount) {
		return "", mcp.ErrResponse
	}
	if invoice {
		return mcp.InvoiceStatus(data)
	}
	return mcp.PaymentStatus(data)
}
func (p *Poller) payment(ctx context.Context, op db.Operation, recovered mcp.Object) error {
	if op.Status == domain.Unknown || op.Status == domain.Reserved {
		return p.unresolved(ctx, op)
	}
	paymentID := op.PaymentID
	var invoice, payment, checkout mcp.Object
	status := domain.Pending
	if op.InvoiceID != "" {
		var err error
		invoice = recovered
		if invoice == nil {
			invoice, err = p.get(ctx, "get_invoice", op.InvoiceID, op.OrderID)
			if err != nil {
				return err
			}
		}
		status, err = verify(invoice, op.InvoiceID, op, true)
		if err != nil {
			return err
		}
		checkout = invoice
		invoicePayment, err := mcp.InvoicePaymentID(invoice)
		if err != nil {
			return err
		}
		if invoicePayment != "" {
			if paymentID != "" && paymentID != invoicePayment {
				return mcp.ErrResponse
			}
			paymentID = invoicePayment
		}
		if paymentID == "" && status == domain.Succeeded {
			return mcp.ErrResponse
		}
	}
	if paymentID != "" {
		var err error
		if recovered != nil && op.InvoiceID == "" {
			payment = recovered
		} else {
			payment, err = p.get(ctx, "get_payment", paymentID, op.OrderID)
			if err != nil {
				return err
			}
		}
		paymentStatus, err := verify(payment, paymentID, op, false)
		if err != nil {
			return err
		}
		if op.InvoiceID == "" {
			checkout = payment
		}
		if op.InvoiceID != "" && paymentStatus == domain.Canceled {
			if status == domain.Succeeded {
				return mcp.ErrResponse
			}
			paymentID = op.PaymentID
		} else {
			status = paymentStatus
		}
	}
	var receipt mcp.Object
	if status == domain.Succeeded {
		if op.Purpose == domain.Diagnostics && op.Reconciled == nil {
			if err := p.applyPayment(ctx, op, status, paymentID, payment, nil, checkout); err != nil {
				return err
			}
		}
		var err error
		receipt, err = p.receipt(ctx, op, paymentID, "")
		if err != nil {
			slog.Warn("receipt_unavailable", "operation_id", op.ID)
		}
	}
	return p.applyPayment(ctx, op, status, paymentID, payment, receipt, checkout)
}
func terminalReceipt(status string) bool {
	return status == domain.Succeeded || status == domain.Canceled
}

func (p *Poller) receipt(ctx context.Context, op db.Operation, paymentID, refundID string) (mcp.Object, error) {
	args := mcp.Object{"limit": 100}
	if refundID == "" {
		args["payment_id"] = paymentID
	} else {
		args["refund_id"] = refundID
	}
	seen := map[string]bool{}
	matches := map[string]mcp.Object{}
	for {
		page, err := p.Guard.Read(ctx, "get_receipts", args, &op.OrderID)
		if err != nil {
			return nil, err
		}
		items, _ := mcp.Items(page)
		for _, row := range items {
			status := mcp.Text(row, "status")
			if matches[status] == nil && mcp.ReceiptMatches(row, paymentID, refundID, op.Amount) {
				matches[status] = row
			}
		}
		cursor := mcp.Text(page, "next_cursor")
		if cursor == "" {
			break
		}
		if seen[cursor] {
			return nil, mcp.ErrResponse
		}
		seen[cursor] = true
		args["cursor"] = cursor
	}
	for _, status := range []string{domain.Succeeded, domain.Pending, domain.Canceled} {
		if row := matches[status]; row != nil {
			return row, nil
		}
	}
	return nil, nil
}

func (p *Poller) unresolved(ctx context.Context, observed db.Operation) error {
	if observed.Status == domain.Reserved && time.Since(observed.Created) < reservationTimeout {
		return nil
	}
	record, err := p.findOperation(ctx, observed, "")
	if err == nil && record != nil {
		op, attachErr := p.attach(ctx, observed, record, nil)
		if attachErr == nil {
			if op == nil {
				return nil
			}
			return p.payment(ctx, *op, record)
		}
	}
	return p.DB.Tx(ctx, func(q pgx.Tx) error {
		order, err := db.LockOrder(ctx, q, observed.OrderID)
		if err != nil {
			return err
		}
		op, err := db.GetPayment(ctx, q, observed.ID)
		if err != nil {
			return err
		}
		if order == nil || op == nil || op.Key != observed.Key || op.Status != domain.Unknown && op.Status != domain.Reserved {
			return nil
		}
		if _, err = q.Exec(ctx, "update payment_ops set status='unknown' where id=$1", op.ID); err != nil {
			return err
		}
		if err = db.Notify(ctx, q, order.ID, &order.Master, "provider_unknown", fmt.Sprint(op.ID),
			db.Object{"purpose": op.Purpose, "operation_key": op.Key}); err != nil {
			return err
		}
		business, err := db.GetBusiness(ctx, q, order.BusinessID)
		if err != nil {
			return err
		}
		for _, actor := range business.Owners {
			if err = db.Notify(ctx, q, order.ID, &actor, "owner_reconciliation", fmt.Sprintf("%d:%d", op.ID, actor), db.Object{
				"operation_id": op.ID, "operation_key": op.Key, "purpose": op.Purpose, "mode": op.Mode, "amount": op.Amount.StringFixed(2),
			}); err != nil {
				return err
			}
		}
		return nil
	})
}

func providerTime(value any) *time.Time {
	s, ok := value.(string)
	if !ok {
		return nil
	}
	t, err := time.Parse(time.RFC3339Nano, s)
	if err != nil {
		return nil
	}
	t = t.UTC()
	return &t
}
func iso(t time.Time) string {
	layout := "2006-01-02T15:04:05-07:00"
	if t.Nanosecond() != 0 {
		layout = "2006-01-02T15:04:05.000000-07:00"
	}
	return t.UTC().Format(layout)
}

func (p *Poller) findOperation(ctx context.Context, op db.Operation, id string) (mcp.Object, error) {
	isInvoice := op.Mode == "invoice"
	tool, stored := "get_payment", op.PaymentID
	if isInvoice {
		tool, stored = "get_invoice", op.InvoiceID
	}
	if id == "" {
		id = op.CandidateID
	}
	if id == "" {
		id = stored
	}
	if id == "" && !isInvoice {
		var err error
		id, err = p.findPaymentID(ctx, op)
		if err != nil {
			return nil, err
		}
	}
	if id == "" {
		return nil, nil
	}
	if _, err := mcp.ObjectID(id); err != nil {
		return nil, err
	}
	record, err := p.get(ctx, tool, id, op.OrderID)
	if err != nil {
		return nil, err
	}
	status, err := verify(record, id, op, isInvoice)
	if err != nil || !mcp.Matches(record, op.Key) {
		return nil, mcp.ErrResponse
	}
	if isInvoice && status == domain.Succeeded {
		if payment, err := mcp.InvoicePaymentID(record); err != nil || payment == "" {
			return nil, mcp.ErrResponse
		}
	}
	if !isInvoice && status == domain.Canceled {
		match, err := p.findPaymentID(ctx, op)
		if err != nil || match != id {
			return nil, mcp.ErrResponse
		}
	}
	return record, nil
}
func (p *Poller) findPaymentID(ctx context.Context, op db.Operation) (string, error) {
	args := mcp.Object{"created_at_gte": iso(op.Created.Add(-5 * time.Minute)), "limit": 100}
	seen := map[string]bool{}
	match := ""
	for range 20 {
		page, err := p.Guard.Read(ctx, "get_payments_list", args, nil)
		if err != nil {
			return "", err
		}
		rows, _ := mcp.Items(page)
		for _, row := range rows {
			if !mcp.Matches(row, op.Key) {
				continue
			}
			id, err := mcp.ObjectID(row["id"])
			if err != nil || match != "" && id != match {
				return "", mcp.ErrResponse
			}
			match = id
		}
		cursor := mcp.Text(page, "next_cursor")
		if cursor == "" {
			return match, nil
		}
		if seen[cursor] {
			break
		}
		seen[cursor] = true
		args["next_cursor"] = cursor
	}
	return "", mcp.ErrResponse
}
func (p *Poller) attach(ctx context.Context, observed db.Operation, record mcp.Object, actor *int64) (*db.Operation, error) {
	field, tool := "payment_id", "create_payment"
	if observed.Mode == "invoice" {
		field, tool = "invoice_id", "create_invoice"
	}
	result, err := mcp.WriteResult(tool, record, observed.Amount, "")
	if err != nil {
		return nil, err
	}
	var matched *db.Operation
	err = p.DB.Tx(ctx, func(q pgx.Tx) error {
		order, err := db.LockOrder(ctx, q, observed.OrderID)
		if err != nil {
			return err
		}
		op, err := db.GetPayment(ctx, q, observed.ID)
		if err != nil {
			return err
		}
		if order == nil || op == nil || op.Key != observed.Key || op.Status != domain.Unknown && op.Status != domain.Reserved {
			return nil
		}
		reason := "provider_match"
		if actor != nil {
			business, err := db.GetBusiness(ctx, q, order.BusinessID)
			if err != nil {
				return err
			}
			if order.BusinessID != p.BusinessID || !slices.Contains(business.Owners, *actor) {
				return services.FlowError("Сверка доступна владельцу этого сервиса.")
			}
			reason = fmt.Sprintf("owner_verified:%d", *actor)
			access, err := db.AccessSchema(ctx, q)
			if err != nil {
				return err
			}
			if access {
				member, err := db.ParticipantID(ctx, q, order.BusinessID, *actor)
				if err != nil {
					return err
				}
				reason = fmt.Sprintf("owner_verified:participant:%d", member)
			}
		}
		existing := op.PaymentID
		if field == "invoice_id" {
			existing = op.InvoiceID
		}
		if existing != "" && existing != result["id"] {
			return mcp.ErrResponse
		}
		var linked bool
		if err = q.QueryRow(ctx, "select exists(select 1 from payment_ops where "+field+"=$2 and id<>$1)", op.ID, result["id"]).Scan(&linked); err != nil {
			return err
		}
		if linked {
			return mcp.ErrResponse
		}
		updated, err := db.ScanPayment(q.QueryRow(ctx, "update payment_ops set "+field+"=$2,candidate_provider_id=null,result=$3,status='pending',reconciled_at=null where id=$1 returning "+db.PaymentColumns, op.ID, result["id"], result))
		if err != nil {
			return err
		}
		matched = &updated
		return db.Audit(ctx, q, "reconcile_payment", &order.ID, true, reason)
	})
	return matched, err
}

func (p *Poller) Reconcile(ctx context.Context, id int, actor int64, providerID string) (string, error) {
	business, err := db.GetBusiness(ctx, p.DB, p.BusinessID)
	if err != nil {
		return "", err
	}
	if !slices.Contains(business.Owners, actor) {
		return "", services.FlowError("Сверка доступна владельцу этого сервиса.")
	}
	op, err := db.One(p.DB.QueryRow(ctx, "select "+db.PaymentColumns+` from payment_ops p where id=$1 and status='unknown'
  and exists(select 1 from work_orders where id=p.work_order_id and business_id=$2)`, id, p.BusinessID), db.ScanPayment)
	if err != nil {
		return "", err
	}
	if op == nil {
		return "", services.FlowError("Операция для сверки не найдена.")
	}
	unconfirmed := services.FlowError("ЮKassa не подтвердила сопоставление. Проверьте ID и код операции.")
	record, err := p.findOperation(ctx, *op, providerID)
	if err != nil || record == nil {
		return "", unconfirmed
	}
	matched, err := p.attach(ctx, *op, record, &actor)
	if err != nil {
		return "", unconfirmed
	}
	if matched != nil {
		if err = p.payment(ctx, *matched, record); err != nil {
			return "", unconfirmed
		}
	}
	current, err := db.GetPayment(ctx, p.DB, id)
	if err != nil {
		return "", err
	}
	return current.Status, nil
}
