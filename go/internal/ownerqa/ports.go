package ownerqa

import (
	"context"
	"encoding/json"
	"time"

	"github.com/shopspring/decimal"
)

// Store supplies the tenant-scoped projections used by the Python analytics services.
// Money columns are exact decimal rubles and nullable SQL values stay nullable.
type Store interface {
	// Owners mirrors OwnerQA.allowed. A missing business has no owners.
	Owners(ctx context.Context, businessID int64) ([]int64, error)
	// WorkOrders mirrors Analytics.work_orders: creation in period and optional current status; ordered by ID.
	WorkOrders(ctx context.Context, businessID int64, period Period, status string) ([]OrderRow, error)
	// ExtraWork mirrors the two Analytics.extra_work queries. Join lines to their approval
	// in the same order, filter to the requested current line statuses, and return all
	// candidate responses without a date filter. Order by line ID and (response date, ID).
	ExtraWork(ctx context.Context, businessID int64, outcome string) ([]ExtraLine, []Approval, error)
	// Consents mirrors Analytics.consents: five human consent types, ordered by (creation, ID).
	Consents(ctx context.Context, businessID int64, period Period) ([]Approval, error)
	// DebtSources mirrors find_unpaid: current completed base revisions (including revision-zero
	// diagnostics), extra_completion events, and all attempts through at (inclusive).
	// Scope both the order and client to the tenant. Sort events and attempts by (creation, ID).
	DebtSources(ctx context.Context, businessID int64, at time.Time) (DebtSources, error)
	// Refunds mirrors Analytics.refunds_by_reason: successful refunds created in period with
	// their same-order approval details.
	Refunds(ctx context.Context, businessID int64, period Period) ([]RefundRow, error)
	// Revenue mirrors Analytics.revenue: succeeded payments by COALESCE(provider_paid_at, reconciled_at).
	// When withLines is true, left-join lines by both order ID and master approval ID.
	Revenue(ctx context.Context, businessID int64, period Period, purpose string, withLines bool) ([]RevenueRow, error)
	// VoiceSamples mirrors Analytics.voice_to_payment_link: sends in period with nonnegative latency.
	VoiceSamples(ctx context.Context, businessID int64, period Period) ([]VoiceSample, error)
	// Reminders mirrors Analytics.unpaid_reminders: reminder and overdue rows queued in period.
	Reminders(ctx context.Context, businessID int64, period Period) ([]ReminderRow, error)
	// ProviderOrders mirrors OwnerMCP._order_ids: verified payment_id, refund_id or invoice_id
	// joined to tenant orders. A blank objectID selects all IDs of that kind.
	ProviderOrders(ctx context.Context, businessID int64, kind ProviderKind, objectID string) (map[string]int64, error)
	// Audit mirrors OwnerTools._audit and DigestSchedule._record. Append an audit_log row
	// with a null work_order_id and a current created_at, then commit before returning.
	Audit(ctx context.Context, event AuditEvent) error
	// LatestDigest mirrors DigestSchedule._due's lookup, by greatest audit_log.id
	// for this exact key (or the key followed by a colon and retry timestamp).
	LatestDigest(ctx context.Context, key string) (AuditEvent, error)
	// ReserveDigest mirrors DigestSchedule._reserve. In one transaction lock the business
	// row, recheck owner membership and DigestDue against the latest event, append a
	// DigestAttempt event, then commit before returning true.
	ReserveDigest(ctx context.Context, businessID, ownerID int64, key string, at time.Time) (bool, error)
}

type OrderRow struct {
	ID     int64
	Status string
}

type Approval struct {
	ID        int64
	OrderID   int64
	Type      string
	CreatedAt time.Time
	Details   map[string]any // Decode integer JSON values losslessly (for example with Decoder.UseNumber).
}

type ExtraLine struct {
	ID        int64
	Name      string
	UnitPrice decimal.Decimal
	Total     decimal.Decimal
	Linked    Approval
}

type DebtSources struct {
	Completed []Completion
	Extras    []ExtraCompletion
	Payments  []PaymentAttempt
}

type Completion struct {
	OrderID     int64
	Client      string
	Revision    int
	CompletedAt time.Time
	Amount      decimal.Decimal
}

type ExtraCompletion struct {
	Approval
	Client string
	Amount decimal.Decimal
}

type PaymentAttempt struct {
	OrderID          int64
	Client           string
	Purpose          string
	MasterApprovalID int64
	CreatedAt        time.Time
	Amount           decimal.Decimal
	Status           string
	Result           map[string]any
}

type RefundRow struct {
	Amount   decimal.Decimal
	Approval map[string]any
	Result   map[string]any
}

type RevenueRow struct {
	PaymentOpID    int64
	Amount         decimal.Decimal
	ProviderPaidAt *time.Time
	MasterID       int64
	LineCode       string
	LineTotal      *decimal.Decimal
}

type VoiceSample struct {
	ReceivedAt time.Time
	SentAt     time.Time
}

type ReminderRow struct {
	Kind        string
	DeliveredAt *time.Time
}

type AuditEvent struct {
	Tool    string
	Allowed bool
	Reason  string
}

type ProviderKind string

const (
	ProviderPayment ProviderKind = "payment"
	ProviderRefund  ProviderKind = "refund"
	ProviderInvoice ProviderKind = "invoice"
)

// MCPReader is the read-only portion of Python's RulesGuard. Adapters preserve its
// read audit and the original provider status, timestamps and amount representation.
// Decode provider JSON numbers losslessly rather than using float64.
type MCPReader interface {
	// GetPayment mirrors RulesGuard.get_payment with order_id.
	GetPayment(ctx context.Context, objectID string, orderID int64) (map[string]any, error)
	// GetInvoice mirrors RulesGuard.get_invoice with order_id.
	GetInvoice(ctx context.Context, objectID string, orderID int64) (map[string]any, error)
	// GetRefund mirrors RulesGuard.get_refund with order_id.
	GetRefund(ctx context.Context, objectID string, orderID int64) (map[string]any, error)
	// GetPaymentsList mirrors RulesGuard.get_payments_list; continuation uses next_cursor.
	GetPaymentsList(ctx context.Context, filters map[string]any) (Page, error)
	// GetRefundsList mirrors RulesGuard.get_refunds_list without order_id; continuation uses next_cursor.
	GetRefundsList(ctx context.Context, filters map[string]any) (Page, error)
	// GetReceipts mirrors RulesGuard.get_receipts without order_id; continuation uses cursor.
	GetReceipts(ctx context.Context, filters map[string]any) (Page, error)
}

type Page struct {
	Items      []map[string]any // An empty provider array is non-nil. Reject malformed pages.
	NextCursor any              // nil, an empty string, or a nonempty string.
}

// LLM mirrors ChatCompletions.tool_turn. Use Chat Completions with tool_choice=auto,
// keep function calls only, and redact secrets in the model and messages before sending,
// including strings inside JSON tool content and arguments. An empty choice can return a zero Turn.
type LLM interface {
	ToolTurn(ctx context.Context, messages []ChatMessage, tools json.RawMessage) (Turn, error)
}

type ChatMessage struct {
	Role       string     `json:"role"`
	Content    *string    `json:"content,omitempty"`
	ToolCallID string     `json:"tool_call_id,omitempty"`
	ToolCalls  []ToolCall `json:"tool_calls,omitempty"`
}

type ToolCall struct {
	ID       string       `json:"id"`
	Type     string       `json:"type"`
	Function ToolFunction `json:"function"`
}

type ToolFunction struct {
	Name      string `json:"name"`
	Arguments string `json:"arguments"`
}

type Turn struct {
	Content *string    `json:"content"`
	Calls   []ToolCall `json:"tool_calls"`
}

type Messenger interface {
	// SendMessage mirrors Message.answer / Bot.send_message. For scheduled delivery
	// return *DigestRejected only for Telegram's confirmed rejection; ambiguous outcomes stay errors.
	SendMessage(ctx context.Context, chatID int64, text string) error
}

type VoiceTranscriber interface {
	// TranscribeVoice mirrors bot.download followed by runtime.stt.transcribe on question.ogg.
	TranscribeVoice(ctx context.Context, fileID string) (string, error)
}

type Clock interface {
	// Now mirrors db.models.now, a current instant.
	Now() time.Time
}

type Router interface {
	// RegisterOwnerQA mirrors register_owner_qa. Run after specific client/master/owner
	// routes and active dialog handlers and before generic text/voice fallback.
	RegisterOwnerQA(handler MessageHandler)
}

type Poller interface {
	// RegisterPaymentObservation mirrors Poller._apply_payment's observation step.
	// Apply to the fresh locked payment after stale status checks, before the terminal-receipt
	// return; persist in the same transaction. Use the verified payment and invoice/checkout data.
	RegisterPaymentObservation(handler PaymentObserver)
	// RegisterPeriodic mirrors DigestSchedule.run: first tick immediately, then wait the
	// interval after each tick, with the worker lifecycle and error isolation.
	RegisterPeriodic(name string, interval time.Duration, tick func(context.Context) error)
}
