package extrawork

import (
	"context"
	"encoding/json"
	"io"
	"time"

	"github.com/shopspring/decimal"
)

// Store scopes feature reads to the configured tenant. The caller supplies the tenant ID.
type Store interface {
	HasAwaitingOffer(ctx context.Context, businessID, actor int64) (bool, error)
	// InTx mirrors sessions.begin(): read committed, commit on nil, roll back on error.
	InTx(context.Context, func(Tx) error) error
	// MasterOrders mirrors Orders.master_orders: at most 30 non-closed orders, newest ID first.
	MasterOrders(ctx context.Context, businessID, actor int64) ([]Order, error)
	// RecoverableDrafts mirrors ExtraWorkPoller.recover_extra_payments: extra_draft in
	// state done on a non-closed tenant order, with no extra payment for the current
	// consent or a confirmed pre-send failure at least one minute old.
	RecoverableDrafts(ctx context.Context, businessID int64) ([]DraftRef, error)
}

// Tx operates on the same pgx transaction as the core services. Missing optional rows
// return nil, nil. Reads see prior writes in the transaction. JSON detail IDs retain
// integer precision (decode with json.Decoder.UseNumber if decoding into a map).
type Tx interface {
	// MasterOrder mirrors Orders.master_order: FOR UPDATE, tenant and assigned actor,
	// then membership in businesses.master_tg_ids. Return the core's user-facing error.
	MasterOrder(ctx context.Context, businessID, orderID, actor int64) (Order, error)
	// ClientOrder mirrors Orders.client_order: FOR UPDATE, tenant and bound Telegram ID.
	ClientOrder(ctx context.Context, businessID, orderID, actor int64) (Order, Client, error)
	// LockedOrder mirrors repositories.locked_order, using FOR UPDATE.
	LockedOrder(ctx context.Context, orderID int64) (*Order, error)
	// LockClientChat mirrors ExtraWork.reply's pg_advisory_xact_lock(bigint). Acquire before the row lock.
	LockClientChat(ctx context.Context, actor int64) error
	// Client loads the order's clients row, as in ExtraWork.confirm and issue.
	Client(ctx context.Context, clientID int64) (Client, error)
	// SavedMethod mirrors Billing._method, looking up the unique client_id.
	SavedMethod(ctx context.Context, clientID int64) (*SavedMethod, error)
	// SaveMethod upserts saved_payment_methods by client_id, as in Poller._save_card.
	SaveMethod(ctx context.Context, clientID int64, method SavedMethod) error
	// Approval loads approvals by PK, as in ExtraWork._get_draft and _question.
	Approval(ctx context.Context, id int64) (*Approval, error)
	// ApprovalForEvent mirrors repositories.approval_for_event (order, type, event_key).
	ApprovalForEvent(ctx context.Context, orderID int64, kind, eventKey string) (*Approval, error)
	// InsertApproval inserts an approvals row and returns its generated ID, as in from_action + flush.
	InsertApproval(context.Context, Approval) (int64, error)
	// UpdateApprovalDetails persists the complete details JSON, as in ExtraWork.status.
	UpdateApprovalDetails(ctx context.Context, id int64, details Details) error
	// OpenRootDrafts mirrors ExtraWork.propose: extra_draft, state draft, null/absent parent.
	OpenRootDrafts(ctx context.Context, orderID int64) ([]Approval, error)
	// ExtraLines mirrors ExtraWork._rows: estimate_lines of kind extra and revision=draftID, sorted by ID.
	ExtraLines(ctx context.Context, orderID, draftID int64) ([]Line, error)
	// InsertExtraLines mirrors ExtraWork._save_draft: kind extra, revision=draftID.
	InsertExtraLines(ctx context.Context, orderID, draftID int64, lines []Line) error
	// UpdateExtraLines persists status and nullable approval_id for the supplied line IDs.
	UpdateExtraLines(context.Context, []Line) error
	// HasClientReply mirrors ExtraWork._reply_recorded: client_extra by actor and event across all orders.
	HasClientReply(ctx context.Context, actor int64, eventKey string) (bool, error)
	// DeliveredOffer mirrors ExtraWork.find_reply: a delivered extra_work notice with
	// non-null data.offer, matching data.message_id and recipient, on a non-closed tenant order.
	DeliveredOffer(ctx context.Context, businessID, actor, messageID int64) (*Notification, error)
	UncertainOffer(ctx context.Context, businessID, actor, orderID int64, target string) (*Notification, error)
	// ClientLimit loads client_limits by work_order_id, as in limit_balance and Billing.set_limit.
	ClientLimit(ctx context.Context, orderID int64) (*ClientLimit, error)
	// PutClientLimit upserts client_limits by work_order_id, as in Billing.set_limit.
	PutClientLimit(ctx context.Context, orderID int64, limit ClientLimit) error
	// LimitCommitments supplies the UNION ALL inputs of rules.extra_limit.limit_used:
	// extra reservations (client_limit, extra-limit: prefix, non-null limit_consent_id),
	// and extra payment_ops linked to a limit, including legacy attempts. For approval
	// rows set Reservation=true. For payment rows set Status; LimitUsed filters these.
	LimitCommitments(ctx context.Context, orderID int64) ([]Commitment, error)
	// Payment loads payment_ops by ID, as in ExtraWork.retry_link. CheckoutURL is
	// normalized from the stored result by RulesGuard.checkout_url.
	Payment(ctx context.Context, id int64) (*Payment, error)
	// PaymentForApproval mirrors ExtraWork.issue's lookup by order, purpose and consent.
	PaymentForApproval(ctx context.Context, orderID int64, purpose string, approvalID int64) (*Payment, error)
	// HasUnpaidExtra mirrors Orders.close: any approved/done extra line with no
	// succeeded extra payment on the same order and master approval (null is unpaid).
	HasUnpaidExtra(ctx context.Context, orderID int64) (bool, error)
	HasActiveExtraPayment(ctx context.Context, orderID, masterApprovalID int64) (bool, error)
	// Notify mirrors repositories.notify: insert once by key, atomically with state changes.
	Notify(context.Context, Notification) error
	// Audit mirrors services.extra_work.audit: append to audit_log.
	Audit(context.Context, Audit) error
}

type Guard interface {
	// CreatePayment mirrors RulesGuard.create_payment / ExtraWorkGuard._reserve_charge.
	// Revalidate consent, current grant and its per-estimate reservation, saved card,
	// completed lines and receipt under the order lock. Enforce operation idempotency
	// and active-attempt exclusion per master approval. For extra links use optional
	// card saving and LinkLimitConsent under the reservation transaction. Return
	// *GuardViolation for policy denials and uncertain outcomes using Python reason codes.
	// Result.Status mirrors RulesGuard.status_of. A pending result has a stored payment row.
	CreatePayment(context.Context, Charge) (*PaymentResult, error)
}

type Parser interface {
	// Parse mirrors EstimateParser.parse using the shared catalog and parser, returning
	// unmatched text and per-item confidences before the feature's 0.8 threshold.
	Parse(ctx context.Context, text string) (ParsedEstimate, error)
}

type Catalog interface {
	// Lookup mirrors domain.estimate.estimate's catalog.by_code lookup.
	Lookup(code string) (CatalogItem, bool)
}

type LLM interface {
	// Complete mirrors ChatCompletions.complete: system + JSON user message, strict
	// repair_estimate JSON schema with the core's JSON-object fallback and redaction.
	Complete(ctx context.Context, system string, request, schema json.RawMessage) (json.RawMessage, error)
}

type Clock interface {
	// Now mirrors db.models.now; nil uses the UTC system clock.
	Now() time.Time
}

type Messenger interface {
	// Send mirrors Message.answer, returning the actual Telegram message ID for ForceReply.
	Send(ctx context.Context, chatID int64, text string, markup Markup) (int64, error)
	// AnswerCallback mirrors CallbackQuery.answer with no text.
	AnswerCallback(ctx context.Context, callbackID string) error
}

type VoiceInput interface {
	// Download mirrors Bot.download; the caller closes the reader.
	Download(ctx context.Context, fileID string) (io.ReadCloser, error)
	// Transcribe mirrors runtime.stt.transcribe on the downloaded finding.ogg audio.
	Transcribe(ctx context.Context, ogg io.Reader) (string, error)
}

// Router dispatches private-chat updates, like the shared Python Dispatcher filters.
// The core retains its error handler and translates FlowError and GuardViolation.
type Router interface {
	// Command mirrors the /extra registration in build_router.
	Command(name string, handler MessageHandler)
	// Message mirrors the finding/answer and conditional client-reply handlers in build_router.
	// A false result with no error allows the next router to inspect the update.
	Message(MessageHandler)
	// Callback registers the verbs of the Python mk callback model. Dispatch the parsed
	// order/arg and share the private-chat FSM with core and other features.
	Callback(verbs []string, handler CallbackHandler)
}

type Poller interface {
	// Tick registers a named, isolated tick handler, as in ExtraWorkPoller._tick_handlers.
	Tick(name string, handler func(context.Context) error)
	// PaymentHooks registers extra handlers in Poller._apply_payment. Use the same
	// transaction and locked order. Invoke Failed only for verified canceled payments,
	// Succeeded only on first reconciliation, and Receipt after updating receipt_status.
	// On false from Failed or Receipt run the core handler, otherwise use the feature's notices.
	PaymentHooks(purpose string, hooks PaymentHooks)
}

type PaymentHooks struct {
	Failed    func(context.Context, Tx, Order, Client, Payment) (bool, error)
	Succeeded func(context.Context, Tx, Client, Payment, map[string]any) error
	Receipt   func(context.Context, Tx, Order, Client, Payment) (bool, error)
}

// Commitment is one row before grouping rules.extra_limit.limit_used by master approval.
type Commitment struct {
	MasterApprovalID int64
	Amount           decimal.Decimal
	Status           string
	Reservation      bool
}
