package extrawork

import (
	"context"
	"fmt"
	"strings"
	"time"
	"unicode"

	"github.com/shopspring/decimal"
)

type LimitBalance struct {
	Grant     *Approval
	Available *decimal.Decimal // nil means an active unlimited grant.
}

func (b LimitBalance) Covers(amount decimal.Decimal) bool {
	return b.Grant != nil && (b.Available == nil || amount.LessThanOrEqual(*b.Available))
}

// LimitUsed mirrors rules.extra_limit.limit_used, with RulesGuard.NON_CANCELED.
// excludedMasterID is zero when determining the balance for a new estimate.
func LimitUsed(ctx context.Context, tx Tx, orderID, excludedMasterID int64) (decimal.Decimal, error) {
	entries, err := tx.LimitCommitments(ctx, orderID)
	if err != nil {
		return decimal.Zero, err
	}
	byMaster := make(map[int64]decimal.Decimal)
	for _, entry := range entries {
		if excludedMasterID != 0 && (entry.MasterApprovalID == excludedMasterID || entry.MasterApprovalID == 0) {
			continue
		}
		if !entry.Reservation && !nonCanceled(entry.Status) {
			continue
		}
		current, exists := byMaster[entry.MasterApprovalID]
		if !exists || entry.Amount.GreaterThan(current) {
			byMaster[entry.MasterApprovalID] = entry.Amount
		}
	}
	used := decimal.Zero
	for _, amount := range byMaster {
		used = used.Add(amount)
	}
	return used, nil
}

func nonCanceled(status string) bool {
	switch status {
	case "reserved", "unknown", "pending", "succeeded":
		return true
	default:
		return false
	}
}

func recorded(a *Approval, orderID int64, at time.Time) bool {
	return a != nil && a.OrderID == orderID && a.Actor > 0 && a.MessageID > 0 && strings.TrimFunc(a.RawText, pythonSpace) != "" &&
		!a.CreatedAt.After(at) && (a.ValidUntil == nil || at.Before(*a.ValidUntil))
}

func (s *Service) balance(ctx context.Context, tx Tx, order Order, client Client) (LimitBalance, error) {
	zero := decimal.Zero
	empty := LimitBalance{Available: &zero}
	if order.Status == closed {
		return empty, nil
	}
	limit, err := tx.ClientLimit(ctx, order.ID)
	if err != nil || limit == nil {
		return empty, err
	}
	grant, err := tx.Approval(ctx, limit.ConsentID)
	if err != nil {
		return empty, err
	}
	if !recorded(grant, order.ID, s.now()) || grant.Type != clientLimit || grant.Purpose != PurposeExtra ||
		grant.Actor != client.TGID || grant.Amount == nil || !limit.Amount.Equal(*grant.Amount) ||
		limit.Unlimited != grant.Details.flag("unlimited") {
		return empty, nil
	}
	if limit.Unlimited {
		return LimitBalance{Grant: grant}, nil
	}
	used, err := LimitUsed(ctx, tx, order.ID, 0)
	if err != nil {
		return empty, err
	}
	remaining := decimal.Max(decimal.Zero, limit.Amount.Sub(used))
	return LimitBalance{Grant: grant, Available: &remaining}, nil
}

// LinkLimitConsent mirrors ExtraWorkGuard._reserve_charge for an extra link. Call
// inside the Guard's reservation transaction with its validated master approval.
// A zero result corresponds to a null payment_ops.limit_consent_id.
func LinkLimitConsent(ctx context.Context, tx Tx, master Approval, amount decimal.Decimal) (int64, error) {
	key := ReservationPrefix + fmt.Sprint(master.Details["draft_id"])
	reservation, err := tx.ApprovalForEvent(ctx, master.OrderID, clientLimit, key)
	if err != nil || reservation == nil {
		return 0, err
	}
	if reservation.Amount == nil || !reservation.Amount.Equal(amount) || reservation.Details.id("master_approval_id") != master.ID {
		return 0, nil
	}
	return reservation.Details.id("limit_consent_id"), nil
}

// CheckClose mirrors the extra-work gate in Orders.close. Call with the order locked
// after checking its main payment status and before closing or expiring approvals.
func CheckClose(ctx context.Context, tx Tx, orderID int64) error {
	unpaid, err := tx.HasUnpaidExtra(ctx, orderID)
	if err != nil {
		return err
	}
	if unpaid {
		return FlowError("Заказ можно закрыть после оплаты согласованных допработ.")
	}
	return nil
}

type LimitOutdated string

func (e LimitOutdated) Error() string { return string(e) }

func ensureLimitEditable(order Order) error {
	switch order.Status {
	case done, "paid", closed:
		return FlowError("Для этого заказа лимит больше нельзя изменить.")
	default:
		return nil
	}
}

func (s *Service) LimitVersion(ctx context.Context, orderID, actor int64) (int64, error) {
	var version int64
	err := s.store.InTx(ctx, func(tx Tx) error {
		order, _, err := tx.ClientOrder(ctx, s.businessID, orderID, actor)
		if err != nil {
			return err
		}
		if err := ensureLimitEditable(order); err != nil {
			return err
		}
		version, err = limitVersion(ctx, tx, orderID)
		return err
	})
	return version, err
}

func limitVersion(ctx context.Context, tx Tx, orderID int64) (int64, error) {
	limit, err := tx.ClientLimit(ctx, orderID)
	if err != nil || limit == nil {
		return 0, err
	}
	return limit.ConsentID, nil
}

type LimitChange struct {
	Amount          decimal.Decimal
	Unlimited       bool
	ExpectedVersion *int64
	PromptID        int64
}

// SetLimit mirrors Billing.set_limit, including event replay before version validation.
func (s *Service) SetLimit(ctx context.Context, orderID int64, action Action, change LimitChange) error {
	amount := change.Amount
	if amount.IsNegative() || amount.GreaterThan(maxAmount) || !amount.Equal(amount.Round(2)) || change.Unlimited && !amount.IsZero() {
		return FlowError("Введите неотрицательную сумму с точностью до копеек.")
	}
	return s.store.InTx(ctx, func(tx Tx) error {
		order, _, err := tx.ClientOrder(ctx, s.businessID, orderID, action.Actor)
		if err != nil {
			return err
		}
		if err := ensureLimitEditable(order); err != nil {
			return err
		}
		existing, err := tx.ApprovalForEvent(ctx, orderID, clientLimit, action.EventKey)
		if err != nil || existing != nil {
			return err
		}
		version, err := limitVersion(ctx, tx, orderID)
		if err != nil {
			return err
		}
		if change.ExpectedVersion != nil && version != *change.ExpectedVersion {
			return LimitOutdated("Настройки лимита уже изменились. Используйте новые кнопки.")
		}
		details := Details{"unlimited": change.Unlimited}
		if change.PromptID != 0 {
			details["prompt_id"], details["limit_version"] = change.PromptID, nil
			if change.ExpectedVersion != nil {
				details["limit_version"] = *change.ExpectedVersion
			}
		}
		grant, err := s.addApproval(ctx, tx, orderID, action, clientLimit, amount, details, nil)
		if err != nil {
			return err
		}
		return tx.PutClientLimit(ctx, orderID, ClientLimit{grant.ID, amount, change.Unlimited})
	})
}

func asciiDigits(text string) string {
	return strings.Map(func(r rune) rune {
		if r < unicode.MaxASCII || !unicode.IsDigit(r) {
			return r
		}
		for _, entry := range unicode.Digit.R16 {
			if int(r) >= int(entry.Lo) && int(r) <= int(entry.Hi) && (int(r)-int(entry.Lo))%int(entry.Stride) == 0 {
				return '0' + rune((int(r)-int(entry.Lo))/int(entry.Stride)%10)
			}
		}
		for _, entry := range unicode.Digit.R32 {
			if uint32(r) >= entry.Lo && uint32(r) <= entry.Hi && (uint32(r)-entry.Lo)%entry.Stride == 0 {
				return '0' + rune((uint32(r)-entry.Lo)/entry.Stride%10)
			}
		}
		return r
	}, text)
}
