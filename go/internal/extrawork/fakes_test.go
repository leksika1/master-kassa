package extrawork

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"sort"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/shopspring/decimal"
)

const (
	masterID = 11
	clientTG = 22
	tenant   = 1
)

func d(value string) decimal.Decimal { return decimal.RequireFromString(value) }

type memoryData struct {
	serial    int64
	orders    map[int64]Order
	clients   map[int64]Client
	methods   map[int64]SavedMethod
	approvals map[int64]Approval
	limits    map[int64]ClientLimit
	lines     map[int64][]Line
	payments  map[int64]Payment
	notices   map[string]Notification
	audits    []Audit
}

type memoryStore struct {
	mu   sync.Mutex
	data memoryData
}

func newMemoryStore() *memoryStore {
	return &memoryStore{data: memoryData{serial: 100,
		orders: map[int64]Order{}, clients: map[int64]Client{}, methods: map[int64]SavedMethod{},
		approvals: map[int64]Approval{}, limits: map[int64]ClientLimit{}, lines: map[int64][]Line{},
		payments: map[int64]Payment{}, notices: map[string]Notification{},
	}}
}

type memoryTx struct {
	*memoryData
	lockedOrder, chatLock int64
}

func (s *memoryStore) InTx(_ context.Context, fn func(Tx) error) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	data := memoryData{serial: s.data.serial, orders: maps.Clone(s.data.orders), clients: maps.Clone(s.data.clients),
		methods: maps.Clone(s.data.methods), approvals: maps.Clone(s.data.approvals), limits: maps.Clone(s.data.limits),
		lines: maps.Clone(s.data.lines), payments: maps.Clone(s.data.payments), notices: maps.Clone(s.data.notices),
		audits: append([]Audit(nil), s.data.audits...)}
	if err := fn(&memoryTx{memoryData: &data}); err != nil {
		return err
	}
	s.data = data
	return nil
}

func (s *memoryStore) MasterOrders(_ context.Context, businessID, actor int64) ([]Order, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	var rows []Order
	for _, order := range s.data.orders {
		if order.BusinessID == businessID && order.MasterTGID == actor && order.Status != closed {
			rows = append(rows, order)
		}
	}
	sort.Slice(rows, func(i, j int) bool { return rows[i].ID > rows[j].ID })
	return rows[:min(len(rows), 30)], nil
}

func (s *memoryStore) RecoverableDrafts(ctx context.Context, businessID int64) ([]DraftRef, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	tx := memoryTx{memoryData: &s.data}
	var refs []DraftRef
	for _, a := range s.data.approvals {
		order := s.data.orders[a.OrderID]
		if a.Type == DraftType && a.Details.text("state") == done && order.BusinessID == businessID && order.Status != closed {
			if p, _ := tx.PaymentForApproval(ctx, a.OrderID, PurposeExtra, a.Details.id("consent_id")); p == nil {
				refs = append(refs, DraftRef{a.OrderID, a.ID})
			}
		}
	}
	return refs, nil
}

func (tx *memoryTx) MasterOrder(_ context.Context, businessID, orderID, actor int64) (Order, error) {
	row, ok := tx.orders[orderID]
	if !ok || row.BusinessID != businessID || row.MasterTGID != actor {
		return Order{}, FlowError("Заказ не найден.")
	}
	if actor != masterID {
		return Order{}, FlowError("Действие доступно мастеру.")
	}
	tx.lockedOrder = orderID
	return row, nil
}

func (tx *memoryTx) ClientOrder(_ context.Context, businessID, orderID, actor int64) (Order, Client, error) {
	row, ok := tx.orders[orderID]
	client := tx.clients[row.ClientID]
	if !ok || row.BusinessID != businessID || client.TGID != actor {
		return Order{}, Client{}, FlowError("Заказ не найден.")
	}
	tx.lockedOrder = orderID
	return row, client, nil
}

func (tx *memoryTx) LockedOrder(_ context.Context, orderID int64) (*Order, error) {
	row, ok := tx.orders[orderID]
	if !ok {
		return nil, nil
	}
	tx.lockedOrder = orderID
	return &row, nil
}

func (tx *memoryTx) LockClientChat(_ context.Context, actor int64) error {
	if tx.lockedOrder != 0 {
		return errors.New("chat lock must precede the order lock")
	}
	tx.chatLock = actor
	return nil
}

func (tx *memoryTx) Client(_ context.Context, id int64) (Client, error) { return tx.clients[id], nil }

func (tx *memoryTx) SavedMethod(_ context.Context, id int64) (*SavedMethod, error) {
	row, ok := tx.methods[id]
	if !ok {
		return nil, nil
	}
	return &row, nil
}

func (tx *memoryTx) SaveMethod(_ context.Context, id int64, method SavedMethod) error {
	tx.methods[id] = method
	return nil
}

func (tx *memoryTx) Approval(_ context.Context, id int64) (*Approval, error) {
	row, ok := tx.approvals[id]
	if !ok {
		return nil, nil
	}
	row.Details = maps.Clone(row.Details)
	return &row, nil
}

func (tx *memoryTx) ApprovalForEvent(ctx context.Context, orderID int64, kind, event string) (*Approval, error) {
	for id, a := range tx.approvals {
		if a.OrderID == orderID && a.Type == kind && a.EventKey == event {
			return tx.Approval(ctx, id)
		}
	}
	return nil, nil
}

func (tx *memoryTx) InsertApproval(ctx context.Context, a Approval) (int64, error) {
	if tx.lockedOrder != a.OrderID {
		return 0, errors.New("approval inserted without order lock")
	}
	if a.Type == clientExtra && a.Details.id("offer_version") != 0 && tx.chatLock != a.Actor {
		return 0, errors.New("client reply inserted without chat lock")
	}
	if previous, _ := tx.ApprovalForEvent(ctx, a.OrderID, a.Type, a.EventKey); previous != nil {
		return 0, errors.New("approval event must be unique per order and type")
	}
	tx.serial++
	a.ID = tx.serial
	a.Details = maps.Clone(a.Details)
	tx.approvals[a.ID] = a
	return a.ID, nil
}

func (tx *memoryTx) UpdateApprovalDetails(_ context.Context, id int64, details Details) error {
	row := tx.approvals[id]
	row.Details = maps.Clone(details)
	tx.approvals[id] = row
	return nil
}

func (tx *memoryTx) OpenRootDrafts(ctx context.Context, orderID int64) ([]Approval, error) {
	var rows []Approval
	for id, a := range tx.approvals {
		if a.OrderID == orderID && a.Type == DraftType && a.Details.text("state") == draftState && a.Details["parent"] == nil {
			row, _ := tx.Approval(ctx, id)
			rows = append(rows, *row)
		}
	}
	return rows, nil
}

func (tx *memoryTx) ExtraLines(_ context.Context, orderID, draftID int64) ([]Line, error) {
	if tx.approvals[draftID].OrderID != orderID {
		return nil, nil
	}
	return append([]Line(nil), tx.lines[draftID]...), nil
}

func (tx *memoryTx) InsertExtraLines(_ context.Context, _, draftID int64, lines []Line) error {
	rows := append([]Line(nil), lines...)
	for i := range rows {
		tx.serial++
		rows[i].ID = tx.serial
	}
	tx.lines[draftID] = rows
	return nil
}

func (tx *memoryTx) UpdateExtraLines(_ context.Context, rows []Line) error {
	for _, update := range rows {
		for draftID, existing := range tx.lines {
			for i, row := range existing {
				if row.ID == update.ID {
					list := append([]Line(nil), existing...)
					list[i].Status, list[i].ApprovalID = update.Status, update.ApprovalID
					tx.lines[draftID] = list
				}
			}
		}
	}
	return nil
}

func (tx *memoryTx) HasClientReply(_ context.Context, actor int64, event string) (bool, error) {
	for _, a := range tx.approvals {
		if a.Type == clientExtra && a.Actor == actor && a.EventKey == event {
			return true, nil
		}
	}
	return false, nil
}

func (s *memoryStore) HasAwaitingOffer(ctx context.Context, businessID, actor int64) (bool, error) {
	var found bool
	err := s.InTx(ctx, func(tx Tx) error {
		mem := tx.(*memoryTx)
		for _, claim := range mem.approvals {
			order := mem.orders[claim.OrderID]
			if order.BusinessID == businessID && order.Status != closed && mem.clients[order.ClientID].TGID == actor &&
				claim.Type == DraftType && claim.Details.text("state") == awaiting {
				found = true
				break
			}
		}
		return nil
	})
	return found, err
}
func (tx *memoryTx) UncertainOffer(_ context.Context, business, actor, orderID int64, target string) (*Notification, error) {
	for _, notice := range tx.notices {
		order := tx.orders[notice.OrderID]
		if notice.Kind == NoticeKind && order.BusinessID == business && order.Status != closed &&
			notice.OrderID == orderID && notice.Recipient == actor && notice.Data.flag("test_uncertain") && notice.Data.text("offer") == target {
			return &notice, nil
		}
	}
	return nil, nil
}
func (tx *memoryTx) DeliveredOffer(_ context.Context, businessID, actor, messageID int64) (*Notification, error) {
	for _, notice := range tx.notices {
		order := tx.orders[notice.OrderID]
		if notice.Kind == NoticeKind && order.BusinessID == businessID && order.Status != closed && notice.Recipient == actor &&
			notice.Data.id("message_id") == messageID && notice.Data.text("offer") != "" {
			return &notice, nil
		}
	}
	return nil, nil
}

func (tx *memoryTx) ClientLimit(_ context.Context, orderID int64) (*ClientLimit, error) {
	row, ok := tx.limits[orderID]
	if !ok {
		return nil, nil
	}
	return &row, nil
}

func (tx *memoryTx) PutClientLimit(_ context.Context, orderID int64, limit ClientLimit) error {
	tx.limits[orderID] = limit
	return nil
}

func (tx *memoryTx) LimitCommitments(_ context.Context, orderID int64) ([]Commitment, error) {
	var rows []Commitment
	for _, a := range tx.approvals {
		if a.OrderID == orderID && a.Purpose == PurposeExtra && a.Type == clientLimit &&
			strings.HasPrefix(a.EventKey, ReservationPrefix) && a.Details["limit_consent_id"] != nil {
			rows = append(rows, Commitment{MasterApprovalID: a.Details.id("master_approval_id"), Amount: a.amount(), Reservation: true})
		}
	}
	for _, p := range tx.payments {
		if p.OrderID == orderID && p.Purpose == PurposeExtra && p.LimitConsentID != 0 {
			rows = append(rows, Commitment{MasterApprovalID: p.MasterApprovalID, Amount: p.Amount, Status: p.Status})
		}
	}
	return rows, nil
}

func (tx *memoryTx) Payment(_ context.Context, id int64) (*Payment, error) {
	row, ok := tx.payments[id]
	if !ok {
		return nil, nil
	}
	return &row, nil
}

func (tx *memoryTx) PaymentForApproval(_ context.Context, orderID int64, purpose string, approvalID int64) (*Payment, error) {
	for _, row := range tx.payments {
		if row.OrderID == orderID && row.Purpose == purpose && row.ApprovalID == approvalID {
			return &row, nil
		}
	}
	return nil, nil
}

func (tx *memoryTx) HasActiveExtraPayment(_ context.Context, orderID, masterID int64) (bool, error) {
	for _, payment := range tx.payments {
		if payment.OrderID == orderID && payment.Purpose == PurposeExtra && payment.MasterApprovalID == masterID && payment.Status != "canceled" {
			return true, nil
		}
	}
	return false, nil
}

func (tx *memoryTx) HasUnpaidExtra(_ context.Context, orderID int64) (bool, error) {
	for draftID, rows := range tx.lines {
		if tx.approvals[draftID].OrderID != orderID {
			continue
		}
		for _, row := range rows {
			if row.Status != done && row.Status != approved {
				continue
			}
			paid := false
			for _, p := range tx.payments {
				if p.OrderID == orderID && p.Purpose == PurposeExtra && p.MasterApprovalID == row.ApprovalID && p.Status == "succeeded" {
					paid = true
				}
			}
			if !paid {
				return true, nil
			}
		}
	}
	return false, nil
}

func (tx *memoryTx) Notify(_ context.Context, n Notification) error {
	if _, exists := tx.notices[n.Key]; !exists {
		tx.notices[n.Key] = n
	}
	return nil
}

func (tx *memoryTx) Audit(_ context.Context, a Audit) error {
	tx.audits = append(tx.audits, a)
	return nil
}

type guardFake struct {
	store      *memoryStore
	charges    []Charge
	nextStatus string
	denial     *GuardViolation
}

func (g *guardFake) CreatePayment(ctx context.Context, charge Charge) (*PaymentResult, error) {
	var result *PaymentResult
	var unknown bool
	err := g.store.InTx(ctx, func(port Tx) error {
		tx := port.(*memoryTx)
		if existing, _ := tx.PaymentForApproval(ctx, charge.OrderID, charge.Purpose, charge.ApprovalID); existing != nil {
			if existing.Status == "unknown" {
				unknown = true
			} else {
				result = &PaymentResult{Status: existing.Status}
			}
			return nil
		}
		if g.denial != nil {
			return g.denial
		}
		consent := tx.approvals[charge.ApprovalID]
		master := tx.approvals[charge.MasterApprovalID]
		if charge.Purpose != PurposeExtra || !master.amount().Equal(charge.Amount) || !consent.amount().Equal(charge.Amount) {
			return errors.New("unexpected Guard charge")
		}
		for _, row := range tx.lines[master.Details.id("draft_id")] {
			if row.Status != done {
				return errors.New("Guard called before work completion")
			}
		}
		g.charges = append(g.charges, charge)
		status := g.nextStatus
		g.nextStatus = ""
		if status == "" {
			status = "succeeded"
			if charge.Mode == linkMode {
				status = "pending"
			}
		}
		tx.serial++
		p := Payment{ID: tx.serial, OrderID: charge.OrderID, ApprovalID: charge.ApprovalID, MasterApprovalID: charge.MasterApprovalID,
			LimitConsentID: consent.Details.id("limit_consent_id"), Purpose: charge.Purpose, Mode: charge.Mode, Status: status, Amount: charge.Amount}
		if p.Mode == linkMode {
			var err error
			p.LimitConsentID, err = LinkLimitConsent(ctx, tx, master, charge.Amount)
			if err != nil {
				return err
			}
			p.CheckoutURL = "https://checkout.example.test"
		}
		tx.payments[p.ID] = p
		unknown = status == "unknown"
		result = &PaymentResult{Status: status}
		return nil
	})
	if unknown {
		return nil, &GuardViolation{Reason: "unknown", Message: "Нужна сверка"}
	}
	return result, err
}

type parserFake func(context.Context, string) (ParsedEstimate, error)

func (p parserFake) Parse(ctx context.Context, text string) (ParsedEstimate, error) {
	return p(ctx, text)
}

type catalogFake map[string]CatalogItem

func (c catalogFake) Lookup(code string) (CatalogItem, bool) { row, ok := c[code]; return row, ok }

type llmFake func(context.Context, string, json.RawMessage, json.RawMessage) (json.RawMessage, error)

func (l llmFake) Complete(ctx context.Context, system string, request, schema json.RawMessage) (json.RawMessage, error) {
	return l(ctx, system, request, schema)
}

type staticClock time.Time

func (c staticClock) Now() time.Time { return time.Time(c) }

type fixture struct {
	t     *testing.T
	ctx   context.Context
	s     *Service
	store *memoryStore
	guard *guardFake
	event int64
}

func newFixture(t *testing.T) *fixture {
	store := newMemoryStore()
	guard := &guardFake{store: store}
	parser := parserFake(func(_ context.Context, text string) (ParsedEstimate, error) {
		items := []ParsedItem{{Code: "COOLANT", Quantity: d("1"), Confidence: 0.99, SourcePhrase: text}}
		switch text {
		case "labor":
			items[0].Code = "LABOR"
		case "voice":
			items[0].Quantity = d("4.5")
			items = append([]ParsedItem{{Code: "PUMP", Quantity: d("1"), Confidence: 0.99}}, items...)
		case "partial":
			items[0].Quantity = d("5")
			items = append([]ParsedItem{{Code: "PUMP", Quantity: d("1"), Confidence: 0.99}}, items...)
		case "half":
			items[0].Quantity = d("0.5")
		case "unmatched":
			items[0].Confidence = 0.79
			return ParsedEstimate{Items: items, Unmatched: []string{"missing"}}, nil
		}
		return ParsedEstimate{Items: items}, nil
	})
	catalog := catalogFake{
		"COOLANT": {"Антифриз", "л", "commodity", d("700"), 1},
		"PUMP":    {"Помпа", "шт", "commodity", d("4900"), 1},
		"LABOR":   {"Нормо-час", "н/ч", "service", d("2400"), 1},
	}
	s := New(tenant, store, guard, parser, catalog, nil, staticClock(time.Date(2026, 12, 6, 0, 0, 0, 0, time.UTC)))
	return &fixture{t: t, ctx: t.Context(), s: s, store: store, guard: guard}
}

func (f *fixture) act(actor int64, text string) Action {
	f.event++
	return Action{Actor: actor, MessageID: f.event, EventKey: fmt.Sprintf("msg:%d", f.event), Text: text}
}

func (f *fixture) order(id int64, amount string, card bool) Order {
	f.t.Helper()
	order := Order{ID: id, BusinessID: tenant, ClientID: id, MasterTGID: masterID, Status: inProgress, TaxSystemCode: 1}
	f.store.data.orders[id] = order
	f.store.data.clients[id] = Client{ID: id, TGID: clientTG, Email: "client@example.test"}
	if card {
		f.store.data.methods[id] = SavedMethod{ID: "card-id", Last4: "2222"}
	}
	if amount != "" {
		limit := LimitChange{Unlimited: amount == "unlimited"}
		if !limit.Unlimited {
			limit.Amount = d(amount)
		}
		must(f.t, f.s.SetLimit(f.ctx, id, f.act(clientTG, "Разрешаю оплату в пределах лимита"), limit))
	}
	return order
}

func (f *fixture) propose(orderID int64, text, want string) int64 {
	f.t.Helper()
	proposal, err := f.s.Propose(f.ctx, orderID, f.act(masterID, text))
	must(f.t, err)
	state, err := f.s.Confirm(f.ctx, orderID, proposal.DraftID, f.act(masterID, "Подтвердить смету"))
	must(f.t, err)
	if state != want {
		f.t.Fatalf("Confirm state = %q, want %q", state, want)
	}
	return proposal.DraftID
}

func (f *fixture) balance(orderID int64, want string) {
	f.t.Helper()
	must(f.t, f.store.InTx(f.ctx, func(tx Tx) error {
		order := f.store.data.orders[orderID]
		balance, err := f.s.balance(f.ctx, tx, order, f.store.data.clients[order.ClientID])
		if err == nil && (want == "unlimited" && balance.Available != nil || want != "unlimited" &&
			(balance.Available == nil || !balance.Available.Equal(d(want)))) {
			return fmt.Errorf("balance = %+v, want %s", balance.Available, want)
		}
		return err
	}))
}

func must(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

func wantError(t *testing.T, err error, text string) {
	t.Helper()
	if err == nil || !strings.Contains(err.Error(), text) {
		t.Fatalf("error = %v, want %q", err, text)
	}
}
