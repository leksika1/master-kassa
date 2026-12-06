package ownerqa

import (
	"context"
	"encoding/json"
	"maps"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/shopspring/decimal"
)

var at = time.Date(2026, 12, 5, 13, 0, 0, 0, time.UTC)
var november = Period{Start: at.AddDate(0, -1, -4), End: at.AddDate(0, 0, -4)}
var december = Period{Start: at.AddDate(0, 0, -4), End: at.AddDate(0, 1, -4)}
var empty = Period{Start: at.AddDate(-1, 0, 0), End: at.AddDate(-1, 0, 1)}

const businessID = 7
const ownerID = 101

type testOrder struct {
	row OrderRow
	at  time.Time
}

type testRevenue struct {
	row     RevenueRow
	date    time.Time
	purpose string
}

type testStore struct {
	mu     sync.Mutex
	owners []int64
	audit  []AuditEvent

	orders    []testOrder
	extra     map[string][]ExtraLine
	responses []Approval
	consents  []Approval
	debts     DebtSources
	refunds   []RefundRow
	revenue   []testRevenue
	samples   []VoiceSample
	reminders []ReminderRow
	ids       map[ProviderKind]map[string]int64
}

func seedStore() *testStore {
	prev := at.AddDate(0, 0, -1)
	nov := at.AddDate(0, 0, -10)
	debt := PaymentAttempt{OrderID: 2, Client: "Борис", Purpose: "final", CreatedAt: at.AddDate(0, 0, -4),
		Amount: dec("6500"), Status: "pending", Result: map[string]any{"confirmation_url": "https://pay.invalid"}}
	return &testStore{
		owners: []int64{ownerID},
		orders: []testOrder{{OrderRow{1, "done"}, nov}, {OrderRow{2, "done"}, nov}, {OrderRow{3, "accepted"}, prev}},
		extra: map[string][]ExtraLine{
			"approved": {{ID: 1, Name: "Работа", Total: dec("2000"), Linked: Approval{ID: 3, OrderID: 1, CreatedAt: nov}},
				{ID: 2, Name: "Детали", Total: dec("1456.78"), Linked: Approval{ID: 3, OrderID: 1, CreatedAt: nov}}},
			"declined": {{ID: 3, Name: "Замена фильтра", Total: dec("900"), Linked: Approval{ID: 4, OrderID: 1, CreatedAt: nov}}},
		},
		responses: []Approval{{ID: 5, OrderID: 1, Type: "client_extra", CreatedAt: prev,
			Details: map[string]any{"classification": "no", "master_approval_id": 4}}},
		consents: []Approval{
			{ID: 5, OrderID: 1, Type: "client_extra", CreatedAt: prev, Details: map[string]any{"classification": "no"}},
			{ID: 6, OrderID: 1, Type: "client_limit", CreatedAt: prev, Details: map[string]any{"decision": "limit"}},
			{ID: 7, OrderID: 1, Type: "client_extra", CreatedAt: prev, Details: map[string]any{"classification": "question"}},
		},
		debts: DebtSources{Payments: []PaymentAttempt{debt, {
			OrderID: 3, Client: "Граница", Purpose: "final", CreatedAt: at.AddDate(0, 0, -3),
			Amount: dec("1700"), Status: "pending",
		}}},
		refunds: []RefundRow{{Amount: dec("300"), Approval: map[string]any{"description": "Гарантия"}}},
		revenue: []testRevenue{
			{RevenueRow{PaymentOpID: 1, Amount: dec("3456.78"), MasterID: 44, LineCode: "LABOR", LineTotal: ptr(dec("2000"))}, nov, "extra"},
			{RevenueRow{PaymentOpID: 1, Amount: dec("3456.78"), MasterID: 44, LineCode: "PARTS", LineTotal: ptr(dec("1456.78"))}, nov, "extra"},
			{RevenueRow{PaymentOpID: 2, Amount: dec("1500"), MasterID: 44}, prev, "diagnostics"},
			{RevenueRow{PaymentOpID: 3, Amount: dec("2300"), MasterID: 45}, prev, "diagnostics"},
		},
		samples: []VoiceSample{{prev.Add(-30 * time.Second), prev}, {prev.Add(-time.Minute), prev},
			{prev.Add(15 * time.Second), prev}},
		reminders: []ReminderRow{{Kind: "reminder"}, {Kind: "overdue", DeliveredAt: &prev}},
		ids: map[ProviderKind]map[string]int64{
			ProviderPayment: {"p-diagnostic": 1, "p-second": 2, "p-extra": 1},
			ProviderInvoice: {"invoice-a": 1},
			ProviderRefund:  {"r-good": 1, "r-pending": 1},
		},
	}
}

func dec(s string) decimal.Decimal { return decimal.RequireFromString(s) }

func ptr[T any](v T) *T { return &v }

type fixedClock time.Time

func (c fixedClock) Now() time.Time { return time.Time(c) }

func service(s *testStore, mcp MCPReader, chat LLM, messenger Messenger, voice VoiceTranscriber) *Service {
	return New(s, businessID, map[string]string{"LABOR": "labor", "PARTS": "parts"},
		mcp, chat, messenger, voice, fixedClock(at))
}

func (s *testStore) Owners(_ context.Context, business int64) ([]int64, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if business != businessID {
		return nil, nil
	}
	return slices.Clone(s.owners), nil
}

func (s *testStore) WorkOrders(_ context.Context, business int64, p Period, status string) ([]OrderRow, error) {
	var rows []OrderRow
	for _, row := range s.orders {
		if business == businessID && p.contains(row.at) && (status == "" || row.row.Status == status) {
			rows = append(rows, row.row)
		}
	}
	return rows, nil
}

func (s *testStore) ExtraWork(_ context.Context, business int64, outcome string) ([]ExtraLine, []Approval, error) {
	if business != businessID {
		return nil, nil, nil
	}
	return s.extra[outcome], s.responses, nil
}

func (s *testStore) Consents(_ context.Context, business int64, p Period) ([]Approval, error) {
	var rows []Approval
	for _, row := range s.consents {
		if business == businessID && p.contains(row.CreatedAt) {
			rows = append(rows, row)
		}
	}
	return rows, nil
}

func (s *testStore) DebtSources(_ context.Context, business int64, now time.Time) (DebtSources, error) {
	if business != businessID {
		return DebtSources{}, nil
	}
	result := s.debts
	result.Payments = slices.DeleteFunc(slices.Clone(s.debts.Payments), func(p PaymentAttempt) bool {
		return p.CreatedAt.After(now)
	})
	return result, nil
}

func (s *testStore) Refunds(_ context.Context, business int64, p Period) ([]RefundRow, error) {
	if business != businessID || !p.contains(at.AddDate(0, 0, -1)) {
		return nil, nil
	}
	return s.refunds, nil
}

func (s *testStore) Revenue(_ context.Context, business int64, p Period, purpose string, withLines bool) ([]RevenueRow, error) {
	var rows []RevenueRow
	seen := make(map[int64]bool)
	for _, row := range s.revenue {
		date := row.date
		if row.row.ProviderPaidAt != nil {
			date = *row.row.ProviderPaidAt
		}
		if business != businessID || !p.contains(date) || purpose != "" && purpose != row.purpose {
			continue
		}
		if withLines || !seen[row.row.PaymentOpID] {
			rows = append(rows, row.row)
			seen[row.row.PaymentOpID] = true
		}
	}
	return rows, nil
}

func (s *testStore) VoiceSamples(_ context.Context, business int64, p Period) ([]VoiceSample, error) {
	var rows []VoiceSample
	for _, row := range s.samples {
		if business == businessID && p.contains(row.SentAt) && !row.SentAt.Before(row.ReceivedAt) {
			rows = append(rows, row)
		}
	}
	return rows, nil
}

func (s *testStore) Reminders(_ context.Context, business int64, p Period) ([]ReminderRow, error) {
	if business != businessID || !p.contains(at.AddDate(0, 0, -1)) {
		return nil, nil
	}
	return s.reminders, nil
}

func (s *testStore) ProviderOrders(_ context.Context, business int64, kind ProviderKind, id string) (map[string]int64, error) {
	result := make(map[string]int64)
	for key, order := range s.ids[kind] {
		if business == businessID && (id == "" || key == id) {
			result[key] = order
		}
	}
	return result, nil
}

func (s *testStore) Audit(_ context.Context, e AuditEvent) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.audit = append(s.audit, e)
	return nil
}

func (s *testStore) latest(key string) AuditEvent {
	for _, e := range slices.Backward(s.audit) {
		if e.Reason == key || strings.HasPrefix(e.Reason, key+":") {
			return e
		}
	}
	return AuditEvent{}
}

func (s *testStore) LatestDigest(_ context.Context, key string) (AuditEvent, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.latest(key), nil
}

func (s *testStore) ReserveDigest(_ context.Context, business, owner int64, key string, now time.Time) (bool, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	due, err := DigestDue(s.latest(key), now)
	if err != nil || !due || business != businessID || !slices.Contains(s.owners, owner) {
		return false, err
	}
	s.audit = append(s.audit, AuditEvent{Tool: DigestAttempt, Allowed: true, Reason: key})
	return true, nil
}

type testReader struct {
	object func(kind ProviderKind, id string, orderID int64) (map[string]any, error)
	page   func(name string, filters map[string]any) (Page, error)
}

func (r testReader) GetPayment(_ context.Context, id string, order int64) (map[string]any, error) {
	return r.object(ProviderPayment, id, order)
}
func (r testReader) GetRefund(_ context.Context, id string, order int64) (map[string]any, error) {
	return r.object(ProviderRefund, id, order)
}
func (r testReader) GetInvoice(_ context.Context, id string, order int64) (map[string]any, error) {
	return r.object(ProviderInvoice, id, order)
}
func (r testReader) GetPaymentsList(_ context.Context, f map[string]any) (Page, error) {
	return r.page("get_payments_list", maps.Clone(f))
}
func (r testReader) GetRefundsList(_ context.Context, f map[string]any) (Page, error) {
	return r.page("get_refunds_list", maps.Clone(f))
}
func (r testReader) GetReceipts(_ context.Context, f map[string]any) (Page, error) {
	return r.page("get_receipts", maps.Clone(f))
}

type scriptLLM struct {
	turns   []Turn
	history [][]ChatMessage
	schema  json.RawMessage
}

func (l *scriptLLM) ToolTurn(_ context.Context, messages []ChatMessage, tools json.RawMessage) (Turn, error) {
	l.history = append(l.history, messages)
	l.schema = tools
	if len(l.turns) == 0 {
		return Turn{}, nil
	}
	turn := l.turns[0]
	l.turns = l.turns[1:]
	return turn, nil
}

func call(name, args string) Turn {
	return Turn{Calls: []ToolCall{{ID: "call-1", Type: "function", Function: ToolFunction{Name: name, Arguments: args}}}}
}

func say(text string) Turn { return Turn{Content: &text} }

func includes(t *testing.T, s, substring string) {
	t.Helper()
	if !strings.Contains(s, substring) {
		t.Errorf("expected %q in %q", substring, s)
	}
}

func check(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}
