package extrawork

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"regexp"
	"strconv"
)

func (s *Service) ReofferPayment(ctx context.Context, target OfferRef, action Action) error {
	return s.store.InTx(ctx, func(tx Tx) error {
		order, err := s.masterOpen(ctx, tx, target.OrderID, action.Actor)
		if err != nil {
			return err
		}
		draft, err := getDraft(ctx, tx, order.ID, target.DraftID)
		if err != nil {
			return err
		}
		if draft.Details.text("state") != paymentDeclined || !draft.Details.flag("done") || draft.Details.id("offer_version") != target.Version {
			return FlowError("Запрос уже изменился. Откройте актуальную карточку заказа.")
		}
		active, err := tx.HasActiveExtraPayment(ctx, order.ID, draft.Details.id("master_id"))
		if err != nil {
			return err
		}
		if active {
			return &GuardViolation{Reason: "active", Message: "По этим работам уже есть оплата или действующая ссылка."}
		}
		client, err := tx.Client(ctx, order.ClientID)
		if err != nil {
			return err
		}
		rows, err := tx.ExtraLines(ctx, order.ID, draft.ID)
		if err != nil {
			return err
		}
		if err := offer(ctx, tx, order, client, draft, rows, nil, ""); err != nil {
			return err
		}
		return audit(ctx, tx, order.ID, "payment_consent_requested_again", true)
	})
}

func (s *Service) Complete(ctx context.Context, orderID, draftID int64, action Action) (*PaymentResult, error) {
	err := s.store.InTx(ctx, func(tx Tx) error {
		if _, err := s.masterOpen(ctx, tx, orderID, action.Actor); err != nil {
			return err
		}
		draft, err := getDraft(ctx, tx, orderID, draftID)
		if err != nil {
			return err
		}
		switch draft.Details.text("state") {
		case done:
			return nil
		case needsReview:
			return changeState(ctx, tx, draft, done, nil)
		case approved:
			rows, err := tx.ExtraLines(ctx, orderID, draftID)
			if err != nil {
				return err
			}
			if err := updateLines(ctx, tx, rows, done); err != nil {
				return err
			}
			if err := changeState(ctx, tx, draft, done, Details{"done": true}); err != nil {
				return err
			}
			if _, err := s.addApproval(ctx, tx, orderID, action, completionType, draft.amount(),
				Details{"draft_id": draft.ID, "master_approval_id": draft.Details.id("master_id")}, nil); err != nil {
				return err
			}
			return audit(ctx, tx, orderID, "work_completed", true)
		default:
			return FlowError("Сначала согласуйте текущую смету допработ с клиентом.")
		}
	})
	if err != nil {
		return nil, err
	}
	return s.Issue(ctx, orderID, draftID)
}

func (s *Service) Issue(ctx context.Context, orderID, draftID int64) (*PaymentResult, error) {
	var charge *Charge
	var client Client
	err := s.store.InTx(ctx, func(tx Tx) error {
		order, err := s.lockedOrder(ctx, tx, orderID)
		if err != nil {
			return err
		}
		if err := open(order); err != nil {
			return err
		}
		draft, err := getDraft(ctx, tx, orderID, draftID)
		if err != nil {
			return err
		}
		state := draft.Details.text("state")
		if (state != approved && state != done) || !draft.Details.flag("done") {
			return nil
		}
		if err := changeState(ctx, tx, draft, done, nil); err != nil {
			return err
		}
		client, err = tx.Client(ctx, order.ClientID)
		if err != nil {
			return err
		}
		lines, err := tx.ExtraLines(ctx, orderID, draftID)
		if err != nil {
			return err
		}
		receipt, err := ReceiptFor(lines, client, order.TaxSystemCode)
		if err != nil {
			return err
		}
		charge = &Charge{OrderID: orderID, ApprovalID: draft.Details.id("consent_id"), MasterApprovalID: draft.Details.id("master_id"),
			Purpose: PurposeExtra, Mode: draft.Details.text("mode"), Amount: total(lines), Receipt: receipt}
		return nil
	})
	if err != nil || charge == nil {
		return nil, err
	}
	result, err := s.guard.CreatePayment(ctx, *charge)
	if err != nil {
		var violation *GuardViolation
		if errors.As(err, &violation) {
			return nil, s.paymentDenied(ctx, draftID, *charge, client, violation, err)
		}
		return nil, err
	}
	if result != nil && result.Status == "pending" {
		if err := s.scheduleLink(ctx, orderID, client.TGID, charge.ApprovalID); err != nil {
			return nil, err
		}
	}
	return result, nil
}

func (s *Service) paymentDenied(ctx context.Context, draftID int64, charge Charge, client Client, violation *GuardViolation, original error) error {
	reoffer := charge.Mode == cardMode && (violation.Reason == "limit" || violation.Reason == "client")
	if !reoffer {
		switch violation.Reason {
		case "amount", "receipt", "master", "client", "work", "mode":
		default:
			return original
		}
	}
	err := s.store.InTx(ctx, func(tx Tx) error {
		order, err := s.lockedOrder(ctx, tx, charge.OrderID)
		if err != nil {
			return err
		}
		if reoffer {
			if err := open(order); err != nil {
				return err
			}
		}
		draft, err := getDraft(ctx, tx, order.ID, draftID)
		if err != nil {
			return err
		}
		if draft.Details.text("state") != done || draft.Details.id("consent_id") != charge.ApprovalID {
			return nil
		}
		if reoffer {
			rows, err := tx.ExtraLines(ctx, order.ID, draftID)
			if err != nil {
				return err
			}
			if err := offer(ctx, tx, order, client, draft, rows, nil, ""); err != nil {
				return err
			}
			return audit(ctx, tx, order.ID, "card_conditions_changed", true)
		}
		if err := changeState(ctx, tx, draft, needsReview, nil); err != nil {
			return err
		}
		if err := tell(ctx, tx, order.ID, order.MasterTGID, fmt.Sprintf("review:%d:%s", charge.ApprovalID, violation.Reason),
			"Оплата допработ приостановлена. "+violation.Error(), nil, ""); err != nil {
			return err
		}
		return audit(ctx, tx, order.ID, "payment_needs_review", false)
	})
	if err != nil || reoffer {
		return err
	}
	return original
}

func (s *Service) scheduleLink(ctx context.Context, orderID, recipient, approvalID int64) error {
	return s.store.InTx(ctx, func(tx Tx) error {
		if _, err := s.lockedOrder(ctx, tx, orderID); err != nil {
			return err
		}
		payment, err := tx.PaymentForApproval(ctx, orderID, PurposeExtra, approvalID)
		if err != nil || payment == nil {
			return err
		}
		if payment.Status != "pending" || payment.CheckoutURL == "" {
			return nil
		}
		return enqueue(ctx, tx, orderID, recipient, "checkout", fmt.Sprint(payment.ID), Details{
			"url": payment.CheckoutURL, "operation_id": payment.ID, "purpose": payment.Purpose,
			"amount": payment.Amount.StringFixed(2), "limit_version": 0,
		})
	})
}

func (s *Service) RetryLink(ctx context.Context, orderID, operationID int64, action Action) (*PaymentResult, error) {
	var draftID int64
	err := s.store.InTx(ctx, func(tx Tx) error {
		order, _, err := s.clientOpen(ctx, tx, orderID, action.Actor)
		if err != nil {
			return err
		}
		operation, err := tx.Payment(ctx, operationID)
		if err != nil {
			return err
		}
		if operation == nil || operation.OrderID != orderID || operation.Purpose != PurposeExtra ||
			operation.Mode != linkMode || operation.Status != "canceled" {
			return FlowError("Эту ссылку нельзя перевыпустить.")
		}
		master, err := tx.Approval(ctx, operation.MasterApprovalID)
		if err != nil {
			return err
		}
		if master == nil {
			return fmt.Errorf("master approval missing for extra payment %d", operationID)
		}
		draft, err := getDraft(ctx, tx, order.ID, master.Details.id("draft_id"))
		if err != nil {
			return err
		}
		previous, err := tx.ApprovalForEvent(ctx, order.ID, clientExtra, action.EventKey)
		if err != nil || previous != nil {
			return err
		}
		if draft.Details.text("state") != linkCanceled || draft.Details.id("consent_id") != operation.ApprovalID {
			return FlowError("По этим допработам уже есть более свежий запрос.")
		}
		evidence, err := s.addApproval(ctx, tx, order.ID, action, clientExtra, operation.Amount, Details{
			"mode": linkMode, "master_approval_id": master.ID, "draft_id": draft.ID, "classification": yes, "retry_of": operation.ID,
		}, nil)
		if err != nil {
			return err
		}
		if err := changeState(ctx, tx, draft, done, Details{"consent_id": evidence.ID}); err != nil {
			return err
		}
		draftID = draft.ID
		return audit(ctx, tx, order.ID, "client_requested_new_link", true)
	})
	if err != nil || draftID == 0 {
		return nil, err
	}
	return s.Issue(ctx, orderID, draftID)
}

// RegisterPoller mirrors ExtraWorkPoller's extra tick and overrides.
func RegisterPoller(poller Poller, service *Service) {
	poller.Tick("extra_payments", service.RecoverPayments)
	poller.PaymentHooks(PurposeExtra, PaymentHooks{service.paymentFailed, paymentSucceeded, receiptNotices})
}

func (s *Service) RecoverPayments(ctx context.Context) error {
	drafts, err := s.store.RecoverableDrafts(ctx, s.businessID)
	if err != nil {
		return err
	}
	for _, ref := range drafts {
		_, err := s.Issue(ctx, ref.OrderID, ref.DraftID)
		if err == nil {
			continue
		}
		if !recoverableIssue(err) {
			return err
		}
		slog.WarnContext(ctx, "extra_payment_waiting", "draft_id", ref.DraftID, "type", fmt.Sprintf("%T", err))
	}
	return nil
}

func paymentDraft(ctx context.Context, tx Tx, orderID int64, operation Payment) (*Approval, error) {
	if operation.Purpose != PurposeExtra {
		return nil, nil
	}
	master, err := tx.Approval(ctx, operation.MasterApprovalID)
	if err != nil || master == nil {
		return nil, err
	}
	if _, found := master.Details["draft_id"]; !found {
		return nil, nil
	}
	return getDraft(ctx, tx, orderID, master.Details.id("draft_id"))
}

func (s *Service) paymentFailed(ctx context.Context, tx Tx, order Order, client Client, operation Payment) (bool, error) {
	if operation.Status != "canceled" {
		return false, nil
	}
	draft, err := paymentDraft(ctx, tx, order.ID, operation)
	if err != nil || draft == nil {
		return false, err
	}
	if operation.Mode == cardMode {
		if err := s.cardCanceled(ctx, tx, order, client, draft, operation); err != nil {
			return true, err
		}
		if draft.Details.text("mode") == linkMode && draft.Details.text("state") == done {
			if err := tell(ctx, tx, order.ID, client.TGID, fmt.Sprintf("canceled-card:%d", operation.ID),
				"Списание за допработы отменено. Пришлём ссылку на оплату.", nil, ""); err != nil {
				return true, err
			}
		}
	} else if order.Status != closed && draft.Details.id("consent_id") == operation.ApprovalID {
		if err := changeState(ctx, tx, draft, linkCanceled, nil); err != nil {
			return true, err
		}
		if err := tell(ctx, tx, order.ID, client.TGID, fmt.Sprintf("canceled-link:%d", operation.ID),
			fmt.Sprintf("Ссылка на оплату допработ (%s) больше не действует.", money(operation.Amount)),
			[]noticeButton{{"Получить новую ссылку", "x_retry", fmt.Sprint(operation.ID)}}, ""); err != nil {
			return true, err
		}
		if err := audit(ctx, tx, order.ID, "canceled_link_waiting_for_client", true); err != nil {
			return true, err
		}
	}
	return true, tell(ctx, tx, order.ID, order.MasterTGID, fmt.Sprintf("canceled:%d", operation.ID),
		fmt.Sprintf("ЮKassa отменила платёж за допработы на %s.", money(operation.Amount)), nil, "")
}

func (s *Service) cardCanceled(ctx context.Context, tx Tx, order Order, client Client, draft *Approval, operation Payment) error {
	if order.Status == closed || draft.Details.text("state") != done || draft.Details.id("consent_id") != operation.ApprovalID {
		return nil
	}
	source, err := tx.Approval(ctx, operation.ApprovalID)
	if err != nil {
		return err
	}
	valid := recorded(source, order.ID, s.now()) && source.Actor == client.TGID
	if valid && source.Type == clientLimit {
		balance, err := s.balance(ctx, tx, order, client)
		if err != nil {
			return err
		}
		valid = balance.Grant != nil && balance.Grant.ID == operation.LimitConsentID
	}
	if !valid {
		rows, err := tx.ExtraLines(ctx, order.ID, draft.ID)
		if err != nil {
			return err
		}
		if err := offer(ctx, tx, order, client, draft, rows, nil, ""); err != nil {
			return err
		}
		return audit(ctx, tx, order.ID, "canceled_card_needs_consent", true)
	}
	classification, ok := source.Details["classification"]
	if !ok {
		return fmt.Errorf("classification missing from extra consent %d", source.ID)
	}
	evidence, err := s.addApproval(ctx, tx, order.ID, source.sourceAction(fmt.Sprintf("extra-fallback:%d", operation.ID)),
		clientExtra, operation.Amount, Details{"mode": linkMode, "draft_id": draft.ID, "master_approval_id": operation.MasterApprovalID,
			"classification": classification, "derived_from": source.ID, "canceled_card_id": operation.ID}, source.ValidUntil)
	if err != nil {
		return err
	}
	if err := changeState(ctx, tx, draft, done, Details{"consent_id": evidence.ID, "mode": linkMode}); err != nil {
		return err
	}
	return audit(ctx, tx, order.ID, "canceled_card_fallback_link", true)
}

var (
	lastFour       = regexp.MustCompile(`^[0-9]{4}$`)
	maskedLastFour = regexp.MustCompile(`[*•]+[\s\p{Z}]*([0-9]{4})(?:$|[^\p{L}\p{N}_])`)
)

func providerValue(primary, fallback any) any {
	var empty bool
	switch value := primary.(type) {
	case nil:
		empty = true
	case string:
		empty = value == ""
	case bool:
		empty = !value
	case json.Number:
		number, _ := strconv.ParseFloat(string(value), 64)
		empty = number == 0
	case float64:
		empty = value == 0
	case []any:
		empty = len(value) == 0
	case map[string]any:
		empty = len(value) == 0
	}
	if empty {
		return fallback
	}
	return primary
}

func paymentSucceeded(ctx context.Context, tx Tx, client Client, operation Payment, payment map[string]any) error {
	if operation.Purpose != PurposeExtra || operation.Mode != linkMode || len(payment) == 0 {
		return nil
	}
	info, _ := payment["payment_method"].(map[string]any)
	saved, hasSaved := info["saved"].(bool)
	var nestedID any
	if saved {
		nestedID = info["id"]
	}
	method, _ := providerValue(payment["payment_method_id"], nestedID).(string)
	if method == "" || len([]rune(method)) > 128 || (hasSaved && !saved) {
		return nil
	}
	card, _ := info["card"].(map[string]any)
	last4, _ := providerValue(card["last4"], payment["card_last4"]).(string)
	if !lastFour.MatchString(last4) {
		title, _ := providerValue(info["title"], payment["payment_method_title"]).(string)
		last4 = ""
		if found := maskedLastFour.FindStringSubmatch(title); found != nil {
			last4 = found[1]
		}
	}
	title := "Сохранённый способ оплаты"
	if last4 != "" {
		title = "Карта *" + last4
	}
	return tx.SaveMethod(ctx, client.ID, SavedMethod{ID: method, Last4: last4, Title: title})
}

func receiptNotices(ctx context.Context, tx Tx, order Order, client Client, operation Payment) (bool, error) {
	if operation.ReceiptStatus == "succeeded" {
		return false, nil
	}
	draft, err := paymentDraft(ctx, tx, order.ID, operation)
	if err != nil || draft == nil {
		return false, err
	}
	state := operation.ReceiptStatus
	if state == "" {
		state = "pending"
	}
	text := "ЮKassa сообщила об ошибке регистрации чека."
	if state == "pending" {
		text = "Проверяем регистрацию чека."
	}
	rows, err := tx.ExtraLines(ctx, order.ID, draft.ID)
	if err != nil {
		return true, err
	}
	if err := tell(ctx, tx, order.ID, client.TGID, fmt.Sprintf("extra-receipt:%d:%s", operation.ID, state),
		"Допработы оплачены. "+text+"\n"+itemsText(rows), nil, ""); err != nil {
		return true, err
	}
	if state == "canceled" {
		return true, enqueue(ctx, tx, order.ID, order.MasterTGID, "receipt_failed", fmt.Sprint(operation.ID),
			Details{"purpose": operation.Purpose, "amount": operation.Amount.StringFixed(2)})
	}
	return true, nil
}
