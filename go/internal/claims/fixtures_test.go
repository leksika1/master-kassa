package claims

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"slices"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

const tenant, orderID, clientID, ownerID, paymentID = 1, 10, 202, 303, 30

type fixedClock struct{ at time.Time }

func (c fixedClock) Now() time.Time { return c.at }

type memoryStore struct {
	mu sync.Mutex
	*memoryTx
}

type memoryTx struct {
	businesses  map[int64]Business
	orders      map[int64]Order
	assets      map[int64]string
	payments    map[int64]Payment
	approvals   map[int64]Approval
	refunds     map[int64]RefundOp
	lines       map[int64][]EstimateLine
	completions map[int64]time.Time
	notices     map[string]Notification
	audits      []Audit
}

func (m *memoryStore) Transaction(ctx context.Context, work func(Tx) error) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	if err := ctx.Err(); err != nil {
		return err
	}
	tx := *m.memoryTx
	tx.approvals = maps.Clone(tx.approvals)
	tx.refunds = maps.Clone(tx.refunds)
	tx.notices = maps.Clone(tx.notices)
	tx.audits = slices.Clone(tx.audits)
	if err := work(&tx); err != nil {
		return err
	}
	m.memoryTx = &tx
	return nil
}

func (m *memoryStore) PendingInvestigations(ctx context.Context, business int64, expired time.Time) ([]InvestigationRef, error) {
	var pending []InvestigationRef
	err := m.Transaction(ctx, func(tx Tx) error {
		data := tx.(*memoryTx)
		for _, claim := range data.approvals {
			if claim.Type != claimType || data.orders[claim.OrderID].BusinessID != business || claim.CreatedAt.After(expired) ||
				field[string](claim.Details, "state") != review || field[int](claim.Details, "version") != 1 {
				continue
			}
			exists, _ := tx.HasProposalCard(claim.OrderID, claim.ID)
			if !exists {
				pending = append(pending, InvestigationRef{claim.OrderID, claim.ID})
			}
		}
		return nil
	})
	return pending, err
}
func (m *memoryTx) HasProposalCard(order, claim int64) (bool, error) {
	for _, notice := range m.notices {
		if notice.OrderID == order && notice.Kind == "claim_proposal" && field[int64](notice.Data, "claim_id") == claim {
			return true, nil
		}
	}
	return false, nil
}
func (m *memoryStore) ClientOrders(_ context.Context, businessID, actor int64) ([]OrderChoice, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	var choices []OrderChoice
	for _, order := range m.orders {
		if order.BusinessID == businessID && order.ClientTelegramID == actor {
			choices = append(choices, OrderChoice{order.ID, m.assets[order.ID]})
		}
	}
	return choices, nil
}

func (m *memoryStore) RefundCandidates(_ context.Context, businessID int64, staleBefore time.Time) ([]RefundOp, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	var result []RefundOp
	for _, op := range m.refunds {
		if m.orders[op.OrderID].BusinessID != businessID {
			continue
		}
		if (op.Status == reserved && !op.CreatedAt.After(staleBefore)) ||
			(op.Status == unknown && op.RefundID == "") ||
			(op.RefundID != "" && (op.Status == pending ||
				(op.Status == succeeded && !terminalReceipt(op.ReceiptStatus)) ||
				(op.Status == canceled && (op.ReceiptStatus == "" ||
					op.ReceiptStatus == noRefundReceipt && !field[bool](op.Result, "claim_cancellation_handled"))))) {
			result = append(result, op)
		}
	}
	return result, nil
}

func memoryRow[T any](rows map[int64]T, id int64) (*T, error) {
	record, found := rows[id]
	if !found {
		return nil, nil
	}
	return &record, nil
}

func (m *memoryTx) Business(id int64, _ bool) (*Business, error) { return memoryRow(m.businesses, id) }
func (m *memoryTx) Order(id int64, _ bool) (*Order, error)       { return memoryRow(m.orders, id) }
func (m *memoryTx) Approval(id int64) (*Approval, error)         { return memoryRow(m.approvals, id) }
func (m *memoryTx) Payment(id int64) (*Payment, error)           { return memoryRow(m.payments, id) }
func (m *memoryTx) Refund(id int64) (*RefundOp, error)           { return memoryRow(m.refunds, id) }

func (m *memoryTx) ClaimByMessage(businessID, actor int64, eventKey string) (*Approval, error) {
	for _, row := range m.approvals {
		if row.Type == claimType && row.Actor == actor && row.EventKey == eventKey && m.orders[row.OrderID].BusinessID == businessID {
			return &row, nil
		}
	}
	return nil, nil
}

func (m *memoryTx) ApprovalForEvent(orderID int64, kind, key string) (*Approval, error) {
	for _, row := range m.approvals {
		if row.OrderID == orderID && row.Type == kind && row.EventKey == key {
			return &row, nil
		}
	}
	return nil, nil
}

func (m *memoryTx) InsertApproval(row Approval) (int64, error) {
	if used, _ := m.ApprovalForEvent(row.OrderID, row.Type, row.EventKey); used != nil {
		return 0, errors.New("duplicate approval")
	}
	row.ID = int64(len(m.approvals) + 1)
	m.approvals[row.ID] = row
	return row.ID, nil
}

func (m *memoryTx) SaveApproval(row Approval) error {
	m.approvals[row.ID] = row
	return nil
}

func (m *memoryTx) Payments(orderID int64) ([]Payment, error) {
	var result []Payment
	for _, row := range m.payments {
		if row.OrderID == orderID {
			result = append(result, row)
		}
	}
	return result, nil
}

func (m *memoryTx) EstimateLines(_, approvalID int64) ([]EstimateLine, error) {
	return m.lines[approvalID], nil
}

func (m *memoryTx) ExtraCompletions(_ int64) (map[int64]time.Time, error) {
	return m.completions, nil
}

func (m *memoryTx) RefundExistsForApproval(approvalID int64) (bool, error) {
	for _, row := range m.refunds {
		if row.ApprovalID == approvalID {
			return true, nil
		}
	}
	return false, nil
}

func (m *memoryTx) RefundLinked(id string) (bool, error) {
	for _, row := range m.refunds {
		if row.RefundID == id {
			return true, nil
		}
	}
	return false, nil
}

func (m *memoryTx) UnlinkedRefunds(paymentOpID int64, amount Money) ([]RefundOp, error) {
	var result []RefundOp
	for _, row := range m.refunds {
		if row.PaymentOpID == paymentOpID && row.Amount == amount && row.RefundID == "" &&
			(row.Status == reserved || row.Status == unknown) {
			result = append(result, row)
		}
	}
	return result, nil
}

func (m *memoryTx) SaveRefund(row RefundOp) error {
	for id, other := range m.refunds {
		if row.RefundID != "" && row.RefundID == other.RefundID && id != row.ID {
			return errors.New("duplicate refund ID")
		}
	}
	m.refunds[row.ID] = row
	return nil
}

func (m *memoryTx) AppendAudit(row Audit) error {
	m.audits = append(m.audits, row)
	return nil
}

func (m *memoryTx) Enqueue(row Notification) error {
	if _, exists := m.notices[row.Key]; !exists {
		m.notices[row.Key] = row
	}
	return nil
}

type llmFunc func(context.Context, []ChatMessage, []Tool) (Turn, error)

func (f llmFunc) ToolTurn(ctx context.Context, messages []ChatMessage, tools []Tool) (Turn, error) {
	return f(ctx, messages, tools)
}

type mcpStub struct {
	payments func(int64, string) (Fields, error)
	refund   func(int64, string) (Fields, error)
	refunds  func(int64, ListFilter) (Fields, error)
	receipts func(int64, ListFilter) (Fields, error)
}

func (m *mcpStub) GetPayment(_ context.Context, orderID int64, id string) (Fields, error) {
	return m.payments(orderID, id)
}
func (m *mcpStub) GetRefund(_ context.Context, orderID int64, id string) (Fields, error) {
	return m.refund(orderID, id)
}
func (m *mcpStub) ListRefunds(_ context.Context, orderID int64, f ListFilter) (Fields, error) {
	return m.refunds(orderID, f)
}
func (m *mcpStub) ListReceipts(_ context.Context, orderID int64, f ListFilter) (Fields, error) {
	return m.receipts(orderID, f)
}

type guardStub struct {
	store      *memoryStore
	at         time.Time
	preview    func(Tx, Payment, Money, []int) error
	beforeSend func(RefundCommand) error
	send       func(RefundCommand, RefundOp) (Fields, error)
	reconcile  func(int64, int64, string, []int, HumanAction) error
	sends      atomic.Int64
}

func (g *guardStub) CheckRefundBalance(_ context.Context, tx Tx, _ Order, p Payment, amount Money, indexes []int) error {
	return g.preview(tx, p, amount, indexes)
}

func (g *guardStub) CreateRefund(ctx context.Context, command RefundCommand) (Fields, error) {
	var op RefundOp
	var existing bool
	err := g.store.Transaction(ctx, func(tx Tx) error {
		consent, err := mustRow(tx.Approval(command.ApprovalID))
		if err != nil {
			return err
		}
		if consent.ValidUntil != nil || consent.Type != ownerRefundType || consent.Purpose != refundPurpose ||
			consent.Actor != ownerID || consent.Amount == nil || *consent.Amount != command.Amount ||
			field[int64](consent.Details, "payment_op_id") != command.PaymentOpID {
			return &GuardViolation{Reason: "owner"}
		}
		m := tx.(*memoryTx)
		for _, row := range m.refunds {
			if row.ApprovalID == consent.ID {
				op, existing = row, true
				return nil
			}
		}
		p, err := mustRow(tx.Payment(command.PaymentOpID))
		if err != nil {
			return err
		}
		if g.beforeSend != nil {
			if err := g.beforeSend(command); err != nil {
				return err
			}
		}
		if err := g.preview(tx, *p, command.Amount, field[[]int](consent.Details, "line_indexes")); err != nil {
			return err
		}
		op = RefundOp{
			ID: int64(len(m.refunds) + 1), OrderID: command.OrderID, PaymentOpID: p.ID, ApprovalID: consent.ID,
			Key: fmt.Sprintf("key-%d", consent.ID), Amount: command.Amount, Status: reserved, CreatedAt: g.at,
		}
		consent.Details = withFields(consent.Details, map[string]any{
			"refund_description_sent": field[string](consent.Details, "description") + " · MK:" + op.Key,
		})
		if err := tx.SaveApproval(*consent); err != nil {
			return err
		}
		return tx.SaveRefund(op)
	})
	if err != nil {
		return nil, err
	}
	if existing {
		for op.Status == reserved {
			if err := g.store.Transaction(ctx, func(tx Tx) error {
				row, err := mustRow(tx.Refund(op.ID))
				if err == nil {
					op = *row
				}
				return err
			}); err != nil {
				return nil, err
			}
			if op.Status == reserved {
				time.Sleep(time.Millisecond)
			}
		}
		if op.Status == unknown {
			return nil, &GuardViolation{Reason: unknown}
		}
		return op.Result, nil
	}
	g.sends.Add(1)
	result, err := g.send(command, op)
	if errors.Is(err, context.Canceled) {
		return nil, err
	}
	saveErr := g.store.Transaction(ctx, func(tx Tx) error {
		if err != nil {
			op.Status = unknown
		} else {
			op.Result, op.RefundID, op.Status = result, field[string](result, "id"), field[string](result, "status")
		}
		return tx.SaveRefund(op)
	})
	if saveErr != nil {
		return nil, saveErr
	}
	return result, err
}

func (g *guardStub) ReconcileExternalRefund(_ context.Context, businessID, paymentOpID int64, id string, indexes []int, action HumanAction) error {
	return g.reconcile(businessID, paymentOpID, id, indexes, action)
}

func fakeBalance(tx Tx, p Payment, amount Money, indexes []int) error {
	if p.Status != succeeded || p.PaymentID == "" {
		return &GuardViolation{Reason: "refund_payment"}
	}
	committed, occupied := Money(0), false
	for _, op := range tx.(*memoryTx).refunds {
		if op.PaymentOpID == p.ID && op.Status != canceled {
			committed += op.Amount
			consent, _ := tx.Approval(op.ApprovalID)
			for _, index := range field[[]int](consent.Details, "line_indexes") {
				occupied = occupied || slices.Contains(indexes, index)
			}
		}
	}
	if committed+amount > p.Amount {
		return &GuardViolation{Reason: "refund_balance"}
	}
	if occupied {
		return &GuardViolation{Reason: "refund_lines"}
	}
	return nil
}

type fixture struct {
	*Service
	db       *memoryStore
	rules    *guardStub
	provider *mcpStub
	payment  Payment
	at       time.Time
}

func setup(t *testing.T) *fixture {
	t.Helper()
	at := time.Date(2026, 12, 6, 10, 0, 0, 0, time.UTC)
	paidAt := at.Add(-time.Hour)
	lines := []EstimateLine{
		{Code: "OIL", Name: "Масло", Unit: "л", VATCode: 1, PaymentSubject: "commodity", QuantityMilli: 4500, UnitPrice: 115000, Total: 517500},
		{Code: "ALIGN", Name: "Развал", Unit: "шт", VATCode: 1, PaymentSubject: "service", QuantityMilli: 2000, UnitPrice: 390000, Total: 780000},
	}
	items := []receiptItem{
		{"Масло, 4,5 л", receiptAmount{"5175.00", "RUB"}, 1, "piece", 1, "commodity", "full_payment"},
		{"Развал", receiptAmount{"3900.00", "RUB"}, 2, "piece", 1, "service", "full_payment"},
	}
	p := Payment{
		ID: paymentID, OrderID: orderID, MasterApprovalID: 70, CreatedAt: paidAt, ProviderPaidAt: &paidAt,
		PaymentID: "provider-payment", Status: succeeded, Purpose: "final", Amount: 1297500,
		Receipt: raw(map[string]any{"items": items, "customer": map[string]string{"email": "client@example.invalid"}, "tax_system_code": 2, "internet": true}),
	}
	db := &memoryStore{memoryTx: &memoryTx{
		businesses: map[int64]Business{tenant: {ID: tenant, OwnerIDs: []int64{ownerID, ownerID}, MasterIDs: []int64{101}}},
		orders:     map[int64]Order{orderID: {ID: orderID, BusinessID: tenant, ClientTelegramID: clientID, Status: "closed", CreatedAt: at.Add(-24 * time.Hour), DoneAt: &paidAt}},
		assets:     map[int64]string{orderID: "Kia Rio"}, payments: map[int64]Payment{paymentID: p},
		lines: map[int64][]EstimateLine{70: lines}, completions: make(map[int64]time.Time),
		approvals: make(map[int64]Approval), refunds: make(map[int64]RefundOp), notices: make(map[string]Notification),
	}}
	provider := &mcpStub{
		payments: func(order int64, id string) (Fields, error) {
			if order != orderID || id != p.PaymentID {
				t.Errorf("unscoped payment read: %d %s", order, id)
			}
			return fields(map[string]any{
				"id": id, "status": succeeded, "amount": receiptAmount{p.Amount.String(), "RUB"}, "contact": "client@example.invalid",
			}), nil
		},
		refund:  func(_ int64, _ string) (Fields, error) { return nil, errors.New("unexpected refund read") },
		refunds: func(_ int64, _ ListFilter) (Fields, error) { return page(nil), nil },
		receipts: func(_ int64, _ ListFilter) (Fields, error) {
			return page(nil, fields(map[string]any{"type": "payment", "status": succeeded, "payment_id": p.PaymentID, "contact": "client@example.invalid"})), nil
		},
	}
	guard := &guardStub{store: db, at: at, preview: fakeBalance, send: func(c RefundCommand, op RefundOp) (Fields, error) {
		db.mu.Lock()
		defer db.mu.Unlock()
		return providerRefund(fmt.Sprintf("refund-%d", op.ID), db.payments[c.PaymentOpID].PaymentID, succeeded, c.Amount), nil
	}}
	catalog := Catalog{
		ItemCategories: map[string]string{"OIL": "parts", "ALIGN": "labor"}, OwnerRefundThreshold: 600000,
		Warranty: map[string]WarrantyRule{
			"parts": {365, "Гарантия на детали", "whole_item"},
			"labor": {90, "Гарантия на работу", "whole_item"},
		},
	}
	return &fixture{New(tenant, catalog, db, guard, provider, scriptedLLM(nil), fixedClock{at}), db, guard, provider, p, at}
}

func page(cursor *string, rows ...Fields) Fields {
	if rows == nil {
		rows = []Fields{}
	}
	return fields(map[string]any{"items": rows, "next_cursor": cursor})
}

func providerRefund(id, payment, status string, amount Money) Fields {
	return fields(map[string]any{"id": id, "payment_id": payment, "status": status, "amount": receiptAmount{amount.String(), "RUB"}})
}

func toolCall(name, args string) ToolCall {
	return ToolCall{ID: name + args, Type: "function", Function: CallFunction{Name: name, Arguments: args}}
}

func scriptedLLM(changes map[string]any) llmFunc {
	return func(_ context.Context, messages []ChatMessage, _ []Tool) (Turn, error) {
		switch len(messages) {
		case 2:
			return Turn{Calls: []ToolCall{toolCall("get_order", "{}"), toolCall("get_warranty", "{}"), toolCall("create_refund", "{}")}}, nil
		case 6:
			args := fmt.Sprintf("{\"payment_ref\":%d}", paymentID)
			return Turn{Calls: []ToolCall{
				toolCall("get_payment", "{\"payment_ref\":-1}"), toolCall("get_payment", args),
				toolCall("get_refunds_list", args), toolCall("get_receipts", args),
			}}, nil
		default:
			p := map[string]any{
				"decision": refundPartial, "payment_ref": paymentID, "line_indexes": []int{0},
				"warranty_category": "parts", "owner_text": "Проверена оплаченная позиция.",
				"client_text": "Предлагаем возврат за указанную позицию.",
			}
			maps.Copy(p, changes)
			return Turn{Content: string(raw(p))}, nil
		}
	}
}

func actorAction(actor, msg int64, text string) HumanAction {
	return HumanAction{Actor: actor, MessageID: msg, EventKey: fmt.Sprintf("msg:%d", msg), Text: text}
}

func ownerAction(msg int64) HumanAction { return actorAction(ownerID, msg, "Подтверждаю") }

func (f *fixture) submit(t *testing.T, msg int64) int64 {
	t.Helper()
	id, err := f.Submit(t.Context(), orderID, actorAction(clientID, msg, "  Снова стучит после ремонта. "))
	if err != nil {
		t.Fatal(err)
	}
	return id
}

func (f *fixture) card(id int64, version int) Notification {
	return f.db.notices[fmt.Sprintf("%d:claim_proposal:%d:%d:%d", orderID, id, version, ownerID)]
}

func (f *fixture) notices(kind string) []Notification {
	var result []Notification
	for _, n := range f.db.notices {
		if n.Kind == kind {
			result = append(result, n)
		}
	}
	return result
}

func requireReason(t *testing.T, err error, reason string) {
	t.Helper()
	var violation *GuardViolation
	if !errors.As(err, &violation) || violation.Reason != reason {
		t.Fatalf("expected denial %q, got %v", reason, err)
	}
}

func readJSON[T any](t *testing.T, raw []byte) T {
	t.Helper()
	var data T
	if err := json.Unmarshal(raw, &data); err != nil {
		t.Fatal(err)
	}
	return data
}
