package extrawork

import (
	"encoding/json"
	"errors"
	"fmt"
	"strconv"
	"strings"
	"time"

	"github.com/shopspring/decimal"
)

const (
	DraftType         = "extra_draft"
	NoticeKind        = "extra_work"
	ReservationPrefix = "extra-limit:"
	PurposeExtra      = "extra"

	answerType     = "extra_answer"
	completionType = "extra_completion"
	masterEstimate = "master_estimate"
	clientLimit    = "client_limit"
	clientExtra    = "client_extra"
	cardMode       = "card"
	linkMode       = "link"

	closed     = "closed"
	inProgress = "in_progress"

	draftState      = "draft"
	superseded      = "superseded"
	awaiting        = "awaiting"
	approved        = "approved"
	done            = "done"
	declined        = "declined"
	proposed        = "proposed"
	revised         = "revised"
	needsReview     = "needs_review"
	linkCanceled    = "link_canceled"
	paymentDeclined = "payment_declined"
)

type Order struct {
	ID, BusinessID, ClientID, MasterTGID int64
	Status                               string
	TaxSystemCode                        int
	ClosedAt                             *time.Time
}

type Client struct {
	ID, TGID     int64 // TGID is zero for an unbound client.
	Email, Phone string
}

type Action struct {
	Actor, MessageID int64
	EventKey, Text   string
}

type Approval struct {
	ID, OrderID, Actor, MessageID    int64
	Type, Purpose, EventKey, RawText string
	Amount                           *decimal.Decimal
	CreatedAt                        time.Time
	ValidUntil                       *time.Time
	Details                          Details
}

type Details map[string]any

func (d Details) text(key string) string {
	value, _ := d[key].(string)
	return value
}

func (d Details) id(key string) int64 {
	switch value := d[key].(type) {
	case int64:
		return value
	case int:
		return int64(value)
	case json.Number:
		number, _ := value.Int64()
		return number
	case float64:
		if value == float64(int64(value)) {
			return int64(value)
		}
	}
	return 0
}

func (d Details) flag(key string) bool {
	value, _ := d[key].(bool)
	return value
}

func (a Approval) amount() decimal.Decimal {
	if a.Amount == nil {
		return decimal.Zero
	}
	return *a.Amount
}

func (a Approval) sourceAction(key string) Action {
	return Action{Actor: a.Actor, MessageID: a.MessageID, EventKey: key, Text: a.RawText}
}

type Line struct {
	ID, ApprovalID                           int64 // zero denotes NULL approval_id.
	Code, Name, Unit, PaymentSubject, Status string
	Quantity, UnitPrice, Total               decimal.Decimal
	VATCode                                  int
}

type CatalogItem struct {
	Name, Unit, PaymentSubject string
	Price                      decimal.Decimal
	VATCode                    int
}

type ParsedEstimate struct {
	Items     []ParsedItem
	Unmatched []string
}

type ParsedItem struct {
	Code, SourcePhrase string
	Quantity           decimal.Decimal
	Confidence         float64
}

type Proposal struct {
	DraftID   int64
	Lines     []Line
	Unmatched []string
}

type DraftRef struct {
	OrderID, DraftID int64
}

type OfferRef struct {
	OrderID, DraftID, Version int64
}

func (r OfferRef) target() string { return fmt.Sprintf("%d.%d", r.DraftID, r.Version) }

func parseOffer(orderID int64, target string) (OfferRef, error) {
	draft, version, found := strings.Cut(target, ".")
	draftID, err1 := strconv.ParseInt(draft, 10, 64)
	value, err2 := strconv.ParseInt(version, 10, 64)
	if !found || err1 != nil || err2 != nil {
		return OfferRef{}, errors.New("invalid extra offer target")
	}
	return OfferRef{OrderID: orderID, DraftID: draftID, Version: value}, nil
}

type ClientLimit struct {
	ConsentID int64
	Amount    decimal.Decimal
	Unlimited bool
}

type SavedMethod struct {
	ID, Last4, Title string // ID is the provider payment_method_id.
}

type Payment struct {
	ID, OrderID, ApprovalID, MasterApprovalID, LimitConsentID int64
	Purpose, Mode, Status, ReceiptStatus, CheckoutURL         string
	Amount                                                    decimal.Decimal
}

type Charge struct {
	OrderID, ApprovalID, MasterApprovalID int64
	Purpose, Mode                         string
	Amount                                decimal.Decimal
	Receipt                               Receipt
}

type PaymentResult struct {
	Status string
}

type Notification struct {
	OrderID, Recipient int64
	Key, Kind          string
	Data               Details
}

type Audit struct {
	OrderID      int64
	Tool, Reason string
	Allowed      bool
}

type FlowError string

func (e FlowError) Error() string { return string(e) }

type GuardViolation struct {
	Reason  string
	Message string // The localized GuardViolation text supplied by the core.
}

func (e *GuardViolation) Error() string {
	if e.Message != "" {
		return e.Message
	}
	return e.Reason
}

// ReceiptError mirrors a receipt_for validation failure before RulesGuard is called.
type ReceiptError string

func (e ReceiptError) Error() string { return string(e) }

func recoverableIssue(err error) bool {
	var guard *GuardViolation
	var flow FlowError
	var receipt ReceiptError
	return errors.As(err, &guard) || errors.As(err, &flow) || errors.As(err, &receipt)
}
