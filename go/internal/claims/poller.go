package claims

import (
	"context"
	"fmt"
	"log/slog"
	"slices"
	"strings"
	"time"
	"unicode"

	"github.com/leksika1/master-kassa/go/internal/db"
	"github.com/leksika1/master-kassa/go/internal/mcp"
	"github.com/shopspring/decimal"
)

const (
	reservationTimeout    = 10 * time.Minute
	investigationDeadline = 90 * time.Second
	refundClockSkew       = 2 * time.Minute
	refundMatchWindow     = 10 * time.Minute
	noRefundReceipt       = "not_applicable"
)

// RegisterPoller adds refund reconciliation and claim recovery to the shared worker.
func RegisterPoller(router PollerRouter, service *Service) {
	router.OnTick("refunds", service.PollRefunds)
	router.OnTick("claims", service.RecoverInvestigations)
}

// PollRefunds mirrors Poller._poll_refunds and isolates each operation.
func (s *Service) PollRefunds(ctx context.Context) error {
	rows, err := s.store.RefundCandidates(ctx, s.businessID, s.clock.Now().Add(-reservationTimeout))
	if err != nil {
		return err
	}
	slices.SortFunc(rows, func(a, b RefundOp) int { return compareIDs(a.ID, b.ID) })
	for _, row := range rows {
		if err := ctx.Err(); err != nil {
			return err
		}
		if err := s.pollRefund(ctx, row); err != nil {
			slog.WarnContext(ctx, "poll_result_unavailable", "model", "RefundOp", "id", row.ID, "type", fmt.Sprintf("%T", err))
		}
	}
	return ctx.Err()
}

func (s *Service) pollRefund(ctx context.Context, observed RefundOp) error {
	if observed.Status == canceled && observed.ReceiptStatus == noRefundReceipt {
		return s.store.Transaction(ctx, func(tx Tx) error {
			order, err := mustRow(tx.Order(observed.OrderID, true))
			if err != nil {
				return err
			}
			operation, err := mustRow(tx.Refund(observed.ID))
			if err != nil || operation.Status != canceled || operation.ReceiptStatus != noRefundReceipt {
				return err
			}
			return s.refundNotices(tx, *order, operation, nil)
		})
	}
	if observed.Status == unknown || observed.Status == reserved {
		recovered, err := s.reconcileRefund(ctx, observed)
		if err != nil || recovered == nil {
			return err
		}
		observed = *recovered
	}
	result, err := s.mcp.GetRefund(ctx, observed.OrderID, observed.RefundID)
	if err != nil {
		return err
	}
	amount, err := validateRefund(result)
	if err != nil || field[string](result, "id") != observed.RefundID || amount != observed.Amount {
		return errProvider
	}
	receipt, err := s.findRefundReceipt(ctx, observed, field[string](result, "payment_id"))
	if err != nil {
		slog.WarnContext(ctx, "refund_receipt_unavailable", "operation_id", observed.ID)
	}
	return s.applyRefund(ctx, observed, result, receipt)
}

func terminalReceipt(status string) bool { return status == succeeded || status == canceled }

func (s *Service) applyRefund(ctx context.Context, observed RefundOp, result, receipt Fields) error {
	status := field[string](result, "status")
	return s.store.Transaction(ctx, func(tx Tx) error {
		order, err := mustRow(tx.Order(observed.OrderID, true))
		if err != nil {
			return err
		}
		operation, err := mustRow(tx.Refund(observed.ID))
		if err != nil {
			return err
		}
		if operation.Key != observed.Key || operation.RefundID != observed.RefundID {
			return nil
		}
		payment, err := mustRow(tx.Payment(operation.PaymentOpID))
		if err != nil {
			return err
		}
		if field[string](result, "payment_id") != payment.PaymentID {
			return errProvider
		}
		if (operation.Status == succeeded || operation.Status == canceled) && operation.Status != status {
			return nil
		}
		operation.Status = status
		operation.Result = withFields(operation.Result, map[string]any{"status": status})
		var finalized Fields
		if status == canceled {
			operation.ReceiptStatus = noRefundReceipt
		} else if receipt != nil && status == succeeded && !terminalReceipt(operation.ReceiptStatus) {
			operation.ReceiptStatus = field[string](receipt, "status")
			if terminalReceipt(operation.ReceiptStatus) {
				finalized = receipt
			}
		}
		if err := tx.SaveRefund(*operation); err != nil || status == pending {
			return err
		}
		return s.refundNotices(tx, *order, operation, finalized)
	})
}

func (s *Service) findRefundReceipt(ctx context.Context, refund RefundOp, paymentID string) (Fields, error) {
	filter := ListFilter{RefundID: refund.RefundID, Limit: 100}
	expected := decimal.New(int64(refund.Amount), -2)
	seen := make(map[string]bool)
	matches := make(map[string]Fields)
	for {
		data, err := s.mcp.ListReceipts(ctx, refund.OrderID, filter)
		if err != nil {
			return nil, err
		}
		rows, next, err := providerPage(data, false)
		if err != nil {
			return nil, err
		}
		for _, row := range rows {
			status := field[string](row, "status")
			if matches[status] != nil || field[string](row, "type") != "refund" {
				continue
			}
			receipt := make(mcp.Object, len(row))
			for name, raw := range row {
				var value any
				if err := db.Decode(raw, &value); err != nil {
					return nil, errProvider
				}
				receipt[name] = value
			}
			if mcp.ReceiptMatches(receipt, paymentID, refund.RefundID, expected) {
				matches[status] = row
			}
		}
		if next == nil || *next == "" {
			break
		}
		if seen[*next] {
			return nil, errProvider
		}
		seen[*next], filter.Cursor = true, *next
	}
	for _, status := range []string{succeeded, pending, canceled} {
		if match := matches[status]; match != nil {
			return match, nil
		}
	}
	return nil, nil
}

type refundMatch struct {
	result Fields
	sentAt time.Time
}

func (s *Service) reconcileRefund(ctx context.Context, observed RefundOp) (*RefundOp, error) {
	var payment *Payment
	var consent *Approval
	err := s.store.Transaction(ctx, func(tx Tx) error {
		if _, err := mustRow(tx.Order(observed.OrderID, true)); err != nil {
			return err
		}
		operation, err := mustRow(tx.Refund(observed.ID))
		if err != nil {
			return err
		}
		if operation.Key != observed.Key || operation.RefundID != "" {
			return nil
		}
		switch operation.Status {
		case reserved:
			if s.clock.Now().Sub(operation.CreatedAt) < reservationTimeout {
				return nil
			}
			operation.Status = unknown
			if err := tx.SaveRefund(*operation); err != nil {
				return err
			}
		case unknown:
		default:
			return nil
		}
		payment, err = mustRow(tx.Payment(operation.PaymentOpID))
		if err != nil {
			return err
		}
		consent, err = mustRow(tx.Approval(operation.ApprovalID))
		return err
	})
	if err != nil || consent == nil {
		return nil, err
	}
	description := refundDescription(consent.Details)
	match, err := s.findRefund(ctx, observed, payment.PaymentID, description)
	if err != nil {
		return nil, err
	}
	var recovered *RefundOp
	err = s.store.Transaction(ctx, func(tx Tx) error {
		order, err := mustRow(tx.Order(observed.OrderID, true))
		if err != nil {
			return err
		}
		operation, err := mustRow(tx.Refund(observed.ID))
		if err != nil {
			return err
		}
		if operation.Key != observed.Key || operation.Status != unknown || operation.RefundID != "" {
			return nil
		}
		if match != nil {
			linked, err := tx.RefundLinked(field[string](match.result, "id"))
			if err != nil {
				return err
			}
			if !linked && field[string](consent.Details, "refund_description_sent") == "" {
				linked, err = legacyRefundConflict(tx, *operation, description, match.sentAt)
				if err != nil {
					return err
				}
			}
			if !linked {
				operation.RefundID = field[string](match.result, "id")
				operation.Status = field[string](match.result, "status")
				operation.Result = match.result
				if err := tx.SaveRefund(*operation); err != nil {
					return err
				}
				recovered = operation
				return audit(tx, order.ID, "refund_reconcile", true, "provider_refund_matched")
			}
		}
		return manualRefundNotices(tx, *order, *operation, *consent)
	})
	return recovered, err
}

func manualRefundNotices(tx Tx, order Order, operation RefundOp, consent Approval) error {
	business, err := mustRow(tx.Business(order.BusinessID, false))
	if err != nil {
		return err
	}
	data := fields(map[string]any{
		"claim_id": field[*int64](consent.Details, "claim_id"), "amount": operation.Amount.String(),
		"operation_key": operation.Key,
	})
	for _, owner := range business.OwnerIDs {
		if err := notify(tx, order.ID, owner, "refund_manual", fmt.Sprintf("%d:%d", operation.ID, owner), data); err != nil {
			return err
		}
	}
	return nil
}

func refundDescription(details Fields) string {
	if sent := field[string](details, "refund_description_sent"); sent != "" {
		return sent
	}
	if _, exists := details["description"]; exists {
		return truncate(field[string](details, "description"), 250)
	}
	return "Возврат по заказу"
}

func refundTimeMatches(createdAt, sentAt time.Time) bool {
	return !sentAt.Before(createdAt.Add(-refundClockSkew)) && !sentAt.After(createdAt.Add(refundMatchWindow))
}

func legacyRefundConflict(tx Tx, operation RefundOp, description string, sentAt time.Time) (bool, error) {
	peers, err := tx.UnlinkedRefunds(operation.PaymentOpID, operation.Amount)
	if err != nil {
		return false, err
	}
	for _, peer := range peers {
		if peer.ID == operation.ID || !refundTimeMatches(peer.CreatedAt, sentAt) {
			continue
		}
		consent, err := mustRow(tx.Approval(peer.ApprovalID))
		if err != nil {
			return false, err
		}
		if refundDescription(consent.Details) == description {
			return true, nil
		}
	}
	return false, nil
}

func (s *Service) findRefund(ctx context.Context, operation RefundOp, paymentID, description string) (*refundMatch, error) {
	if paymentID == "" {
		return nil, nil
	}
	filter := ListFilter{
		PaymentID: paymentID, Limit: 100,
		CreatedAtGTE: isoDateTime(operation.CreatedAt.Add(-refundClockSkew)),
		CreatedAtLTE: isoDateTime(operation.CreatedAt.Add(refundMatchWindow)),
	}
	var found *refundMatch
	seen := make(map[string]bool)
	for range 20 {
		data, err := s.mcp.ListRefunds(ctx, operation.OrderID, filter)
		if err != nil {
			return nil, err
		}
		rows, next, err := providerPage(data, true)
		if err != nil {
			return nil, err
		}
		for _, row := range rows {
			if field[string](row, "payment_id") != paymentID || field[string](row, "description") != description {
				continue
			}
			amount, _ := parseAmount(row["amount"])
			if amount != operation.Amount {
				continue
			}
			at, err := mcp.ParseProviderTime(field[string](row, "created_at"))
			if err != nil {
				return nil, nil
			}
			if !refundTimeMatches(operation.CreatedAt, at) {
				continue
			}
			id := field[string](row, "id")
			if found != nil && field[string](found.result, "id") != id {
				return nil, nil
			}
			result := fields(map[string]any{
				"id": id, "status": row["status"], "payment_id": paymentID,
				"amount": receiptAmount{Value: operation.Amount.String(), Currency: "RUB"},
			})
			if url := providerCheckoutURL(row); url != "" {
				result["confirmation_url"] = raw(url)
			}
			found = &refundMatch{result: result, sentAt: at}
		}
		if next == nil {
			return found, nil
		}
		if seen[*next] {
			return nil, nil
		}
		seen[*next], filter.Cursor = true, *next
	}
	return nil, nil
}

func providerCheckoutURL(row Fields) string {
	url := field[string](row, "url")
	if url == "" {
		url = field[string](row, "confirmation_url")
	}
	if url == "" {
		url = field[string](field[Fields](row, "confirmation"), "confirmation_url")
	}
	if strings.HasPrefix(url, "https://") && strings.IndexFunc(url, unicode.IsSpace) < 0 {
		return url
	}
	return ""
}

func (s *Service) refundNotices(tx Tx, order Order, operation *RefundOp, receipt Fields) error {
	if operation.Status == canceled && field[bool](operation.Result, "claim_cancellation_handled") {
		return nil
	}
	consent, err := mustRow(tx.Approval(operation.ApprovalID))
	if err != nil {
		return err
	}
	business, err := mustRow(tx.Business(order.BusinessID, false))
	if err != nil {
		return err
	}
	claimID := field[*int64](consent.Details, "claim_id")
	client := order.ClientTelegramID
	var claim *Approval
	if claimID != nil {
		claim, err = tx.Approval(*claimID)
		if err != nil {
			return err
		}
		if claim != nil {
			client = claim.Actor
		}
	}
	recipients := append(slices.Clone(business.OwnerIDs), client)
	for _, recipient := range recipients {
		suffix := fmt.Sprintf("%d:%s:%d", operation.ID, operation.Status, recipient)
		if err := notify(tx, order.ID, recipient, "refund_status", suffix, fields(map[string]any{
			"claim_id": claimID, "amount": operation.Amount.String(), "status": operation.Status,
		})); err != nil {
			return err
		}
		if receipt != nil {
			suffix = fmt.Sprintf("%d:%d", operation.ID, recipient)
			if err := notify(tx, order.ID, recipient, "refund_receipt", suffix, fields(map[string]any{
				"claim_id": claimID, "status": receipt["status"], "fiscal": receipt["fiscal_document_number"],
			})); err != nil {
				return err
			}
		}
	}
	if operation.Status == canceled {
		if err := s.reopenCanceledRefund(tx, order, *business, claim, consent); err != nil {
			return err
		}
		operation.Result = withFields(operation.Result, map[string]any{"claim_cancellation_handled": true})
		return tx.SaveRefund(*operation)
	}
	return nil
}

func (s *Service) reopenCanceledRefund(tx Tx, order Order, business Business, claim, consent *Approval) error {
	if claim == nil || claim.Type != claimType || claim.OrderID != order.ID ||
		field[string](claim.Details, "state") != approved || !isRefund(field[string](claim.Details, "decision")) {
		return nil
	}
	version := field[int](claim.Details, "version")
	if version != field[int](consent.Details, "version") {
		return nil
	}
	at := s.clock.Now().UTC()
	if consent.ValidUntil == nil || consent.ValidUntil.After(at) {
		consent.ValidUntil = &at
		if err := tx.SaveApproval(*consent); err != nil {
			return err
		}
	}
	claim.Details = withFields(claim.Details, map[string]any{
		"state": proposed, "version": version + 1,
		"owner_text": "ЮKassa отменила возврат. Проверьте предложение и подтвердите его снова.",
	})
	if err := tx.SaveApproval(*claim); err != nil {
		return err
	}
	if err := audit(tx, order.ID, "claim_reopen", true, "provider_refund_canceled"); err != nil {
		return err
	}
	return ownerCards(tx, order, business, *claim)
}
