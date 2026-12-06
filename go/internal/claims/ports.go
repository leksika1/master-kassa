package claims

import (
	"context"
	"encoding/json"
	"time"
)

// Money is an exact amount in RUB kopecks. A database NUMERIC(14,2) must
// round-trip through Money without conversion through floating-point.
type Money int64

// Fields preserves optional and unknown JSON keys on shared database records.
type Fields map[string]json.RawMessage

type Business struct {
	ID        int64
	OwnerIDs  []int64
	MasterIDs []int64
}

type Order struct {
	ID, BusinessID, ClientTelegramID     int64 // ClientTelegramID is zero for SQL NULL.
	MasterTelegramID                     int64
	Status                               string
	CreatedAt                            time.Time
	DiagnosticsDoneAt, DoneAt            *time.Time
	ClientName, ClientEmail, ClientPhone string
}

type OrderChoice struct {
	ID    int64
	Asset string
}

type Payment struct {
	ID, OrderID, MasterApprovalID int64
	Status, Purpose, PaymentID    string
	Amount                        Money
	Receipt                       json.RawMessage
	CreatedAt                     time.Time
	ProviderPaidAt                *time.Time
}

type EstimateLine struct {
	Code, Name, Unit, PaymentSubject string
	QuantityMilli                    int64
	UnitPrice, Total                 Money
	VATCode                          int
}

type HumanAction struct {
	Actor, MessageID int64
	EventKey, Text   string
}

type Approval struct {
	ID, OrderID   int64
	Type, Purpose string
	Amount        *Money
	HumanAction
	CreatedAt  time.Time
	ValidUntil *time.Time
	Details    Fields
}

type RefundOp struct {
	ID, OrderID, PaymentOpID, ApprovalID int64
	Key, RefundID, Status, ReceiptStatus string
	Amount                               Money
	Result                               Fields
	CreatedAt                            time.Time
}

type Notification struct {
	OrderID, Recipient int64
	Key, Kind          string
	Data               Fields
}

type Audit struct {
	OrderID      int64
	Tool, Reason string
	Allowed      bool
}

// Store maps the feature to the shared Alembic schema. Missing rows returned
// by Tx lookups are nil with no error. Transactions must use read committed
// visibility, expose detached snapshots, and persist only explicit writes.
type InvestigationRef struct{ OrderID, ID int64 }

type Store interface {
	PendingInvestigations(ctx context.Context, businessID int64, expired time.Time) ([]InvestigationRef, error)
	// ClientOrders mirrors Claims.choices: tenant + client Telegram ID, with asset descriptions.
	ClientOrders(ctx context.Context, businessID, actor int64) ([]OrderChoice, error)
	// Transaction mirrors sessions.begin; return the callback error after rollback.
	Transaction(ctx context.Context, work func(Tx) error) error
	// RefundCandidates mirrors Poller._poll_refunds: stale reserved, unlinked
	// unknown, linked pending, linked succeeded with no terminal receipt, and
	// linked canceled with no receipt status or unhandled claim cancellation. Scope by tenant.
	RefundCandidates(ctx context.Context, businessID int64, staleBefore time.Time) ([]RefundOp, error)
}

// Tx is also passed to Guard.CheckRefundBalance. Both adapters must share the
// same underlying transaction so audits and outbox records commit together.
type Tx interface {
	// Business mirrors Claims.submit: lock the businesses row with FOR UPDATE
	// when lock is true, before taking the order lock for claim insertion.
	Business(id int64, lock bool) (*Business, error)
	// Order mirrors locked_order: FOR UPDATE on work_orders only when lock is
	// true. Return the client Telegram ID from the related client.
	Order(id int64, lock bool) (*Order, error)
	// Approval mirrors session.get(Approval); a second call after locking must see committed changes.
	Approval(id int64) (*Approval, error)
	// ClaimByMessage mirrors Claims._by_message across orders in the same business.
	ClaimByMessage(businessID, actor int64, eventKey string) (*Approval, error)
	// ApprovalForEvent mirrors approval_for_event.
	ApprovalForEvent(orderID int64, kind, key string) (*Approval, error)
	// InsertApproval mirrors from_action + flush, returning the assigned ID.
	InsertApproval(approval Approval) (int64, error)
	// SaveApproval updates details and valid_until on the existing row.
	SaveApproval(approval Approval) error
	HasProposalCard(orderID, claimID int64) (bool, error)
	// Payment mirrors session.get(PaymentOp).
	Payment(id int64) (*Payment, error)
	// Payments mirrors ClaimTools.load_order and Claims.payment_choices; return all rows for the order.
	Payments(orderID int64) ([]Payment, error)
	// EstimateLines mirrors order_lines, filtered by approval and ordered by ID.
	EstimateLines(orderID, approvalID int64) ([]EstimateLine, error)
	// ExtraCompletions mirrors ClaimTools.load_order: extra_completion approvals
	// of purpose extra, earliest created_at by integer master_approval_id.
	ExtraCompletions(orderID int64) (map[int64]time.Time, error)
	// Refund mirrors Poller._reconcile_unknown_refund's lookup under the order lock (FOR UPDATE).
	Refund(id int64) (*RefundOp, error)
	// RefundExistsForApproval mirrors Claims._reopen_if_unreserved; include every status.
	RefundExistsForApproval(approvalID int64) (bool, error)
	// RefundLinked mirrors Poller._reconcile_unknown_refund's global refund_id lookup.
	RefundLinked(providerID string) (bool, error)
	// UnlinkedRefunds mirrors Poller._legacy_refund_conflict: same payment and amount, reserved or unknown.
	UnlinkedRefunds(paymentOpID int64, amount Money) ([]RefundOp, error)
	// SaveRefund updates refund_id, status, result and receipt_status; enforce the unique provider ID.
	SaveRefund(operation RefundOp) error
	// AppendAudit mirrors RulesGuard._audit.
	AppendAudit(audit Audit) error
	// Enqueue mirrors repositories.notify; use the supplied stable key to deduplicate.
	Enqueue(notification Notification) error
}

type RefundCommand struct {
	OrderID, ApprovalID, PaymentOpID int64
	Amount                           Money
	Receipt                          json.RawMessage
}

type Guard interface {
	// CheckRefundBalance mirrors RulesGuard.check_refund_balance. Require a
	// succeeded local and live payment of this order with the same ID and
	// amount. Deduplicate linked provider and local refund totals. Occupied
	// lines include reserved, unknown, pending, and succeeded local refunds,
	// and eligible external refunds mapped by receipt or owner consent. Block
	// unmapped external refunds. Write external-refund review notices and
	// read audits in tx even when returning a *GuardViolation.
	CheckRefundBalance(ctx context.Context, tx Tx, order Order, payment Payment, amount Money, indexes []int) error
	// CreateRefund mirrors RulesGuard.create_refund. Read committed owner
	// consent and validate its actor, type, purpose, timestamps, payment,
	// amount and selected lines. Lock the order and recheck balance before
	// reservation. Deduplicate by (order, purpose, approval). Commit the
	// reservation and refund_description_sent with the " · MK:{key}" marker
	// before sending. Return the stored result on repeat and allow resending
	// only after a definitive not_sent result. Accept only pending, succeeded
	// or canceled with matching payment and amount. Persist unknown on
	// ambiguous outcomes for the poller. Use *GuardViolation for denials.
	CreateRefund(ctx context.Context, command RefundCommand) (Fields, error)
	// ReconcileExternalRefund mirrors RulesGuard.reconcile_external_refund.
	// It verifies the owner, payment and external refund, validates the
	// selected lines and records external_refund_reconciliation under the
	// order lock with event key "{payment_op_id}:{sha256(refund_id)}".
	ReconcileExternalRefund(ctx context.Context, businessID, paymentOpID int64, refundID string, indexes []int, action HumanAction) error
}

type ListFilter struct {
	PaymentID, RefundID, Cursor string
	CreatedAtGTE, CreatedAtLTE  string
	Limit                       int
}

// MCPReader uses audited RulesGuard reads, with the order ID only in the
// audit context. Return malformed provider responses as MCP/read errors.
type MCPReader interface {
	// GetPayment mirrors RulesGuard.get_payment.
	GetPayment(ctx context.Context, orderID int64, paymentID string) (Fields, error)
	// GetRefund mirrors RulesGuard.get_refund.
	GetRefund(ctx context.Context, orderID int64, refundID string) (Fields, error)
	// ListRefunds mirrors RulesGuard.get_refunds_list; serialize Cursor as next_cursor.
	ListRefunds(ctx context.Context, orderID int64, filter ListFilter) (Fields, error)
	// ListReceipts mirrors RulesGuard.get_receipts; serialize Cursor as cursor.
	ListReceipts(ctx context.Context, orderID int64, filter ListFilter) (Fields, error)
}

type Tool struct {
	Type     string       `json:"type"`
	Function ToolFunction `json:"function"`
}

type ToolFunction struct {
	Name        string `json:"name"`
	Description string `json:"description"`
	Parameters  Fields `json:"parameters"`
}

type ToolCall struct {
	ID       string       `json:"id"`
	Type     string       `json:"type"`
	Function CallFunction `json:"function"`
}

type CallFunction struct {
	Name      string `json:"name"`
	Arguments string `json:"arguments"`
}

type ChatMessage struct {
	Role       string     `json:"role"`
	Content    string     `json:"content,omitempty"`
	ToolCalls  []ToolCall `json:"tool_calls,omitempty"`
	ToolCallID string     `json:"tool_call_id,omitempty"`
}

type Turn struct {
	Content string
	Calls   []ToolCall
}

type LLM interface {
	// ToolTurn mirrors ClaimChat.turn and ChatCompletions.tool_turn. Normalize
	// the common client's response to Turn and apply its secret redaction to
	// the transcript, including JSON strings in tool arguments and results.
	ToolTurn(ctx context.Context, messages []ChatMessage, tools []Tool) (Turn, error)
}

type Clock interface {
	// Now mirrors db.models.now, including for warranty and reservation deadlines.
	Now() time.Time
}

type Button struct {
	Text         string `json:"text"`
	CallbackData string `json:"callback_data"`
}

type Keyboard [][]Button

type Message struct {
	ChatID, Actor, ID int64
	Text              string
	ReplyToMessageID  int64
}

type Callback struct {
	ID, Data string
	Actor    int64
	Message  Message
}

type Messenger interface {
	// Send mirrors message.answer and notification delivery; nil omits the keyboard.
	Send(ctx context.Context, chatID int64, text string, keyboard Keyboard) error
	// EditKeyboard mirrors edit_reply_markup; nil clears the keyboard.
	EditKeyboard(ctx context.Context, chatID, messageID int64, keyboard Keyboard) error
	// AnswerCallback mirrors callback.answer.
	AnswerCallback(ctx context.Context, callbackID string) error
}

type Router interface {
	// OnCommand mirrors router.message.register(Command). Supply parsed arguments.
	OnCommand(command string, handler func(context.Context, Message, string, Session) error)
	// OnText mirrors the claim dialog and standalone text handlers. False
	// with a nil error passes the update to the next router. Supply the shared
	// per-chat/user session and present FlowError and GuardViolation to the user.
	OnText(handler func(context.Context, Message, Session) (bool, error))
	// OnCallback mirrors ClaimAction.filter. False passes an unmatched update on.
	OnCallback(prefix string, handler func(context.Context, Callback, Session) (bool, error))
}

type Session interface {
	// State and SetState mirror get_state and set_state; an empty string denotes no FSM state.
	State() string
	SetState(state string)
	// Get and Set mirror get_data and update_data; nil clears the given key.
	Get(key string, value any) bool
	Set(key string, value any)
}

type PollerRouter interface {
	// OnTick mirrors Poller._tick_handlers; isolate errors from other handlers.
	OnTick(name string, handler func(context.Context) error)
}
