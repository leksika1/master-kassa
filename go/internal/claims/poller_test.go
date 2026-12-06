package claims

import (
	"context"
	"errors"
	"fmt"
	"maps"
	"slices"
	"strings"
	"testing"
	"time"
)

type tickRouter map[string]func(context.Context) error

func (r tickRouter) OnTick(name string, handler func(context.Context) error) { r[name] = handler }

func TestCanceledRefundNeedsNewApprovalIncludingLegacyCancellation(t *testing.T) {
	for _, legacy := range []bool{false, true} {
		t.Run(fmt.Sprintf("legacy=%t", legacy), func(t *testing.T) {
			f := setup(t)
			f.rules.send = func(c RefundCommand, op RefundOp) (Fields, error) {
				return providerRefund(fmt.Sprintf("refund-%d", op.ID), f.payment.PaymentID, canceled, c.Amount), nil
			}
			id := f.submit(t, 20)
			if _, err := f.Approve(t.Context(), id, 1, ownerAction(21), false, nil); err != nil {
				t.Fatal(err)
			}
			op := f.db.refunds[1]
			if legacy {
				op.ReceiptStatus = noRefundReceipt
				f.db.refunds[1] = op
			}
			reads := 0
			f.provider.refund = func(_ int64, id string) (Fields, error) {
				reads++
				return providerRefund(id, f.payment.PaymentID, canceled, op.Amount), nil
			}
			for range 2 {
				if err := f.PollRefunds(t.Context()); err != nil {
					t.Fatal(err)
				}
			}
			if (legacy && reads != 0) || (!legacy && reads != 1) {
				t.Fatalf("unexpected provider reads: %d", reads)
			}
			claim := f.db.approvals[id]
			if field[int](claim.Details, "version") != 2 || field[string](claim.Details, "state") != proposed ||
				f.db.approvals[op.ApprovalID].ValidUntil == nil || !field[bool](f.db.refunds[1].Result, "claim_cancellation_handled") ||
				len(f.notices("claim_proposal")) != 2 {
				t.Fatalf("cancellation did not reopen exactly once: %+v, %+v", claim, f.db.refunds[1])
			}
			if _, err := f.Approve(t.Context(), id, 1, ownerAction(22), false, nil); err == nil || f.rules.sends.Load() != 1 {
				t.Fatalf("old approval was accepted: %v", err)
			}
			if _, err := f.Approve(t.Context(), id, 2, ownerAction(23), false, nil); err != nil || f.rules.sends.Load() != 2 {
				t.Fatalf("fresh approval did not send one refund: %v", err)
			}
		})
	}
}

func TestRefundPollerStatusAndLateReceipt(t *testing.T) {
	for _, outcome := range []string{succeeded, canceled} {
		for _, receiptOutcome := range []string{succeeded, canceled} {
			t.Run(outcome+"/"+receiptOutcome, func(t *testing.T) {
				f := setup(t)
				f.rules.send = func(c RefundCommand, _ RefundOp) (Fields, error) {
					return providerRefund("r1", f.payment.PaymentID, pending, c.Amount), nil
				}
				claimID := f.submit(t, 20)
				if _, err := f.Approve(t.Context(), claimID, 1, ownerAction(21), false, nil); err != nil {
					t.Fatal(err)
				}
				status, receiptStatus := pending, pending
				f.provider.refund = func(order int64, id string) (Fields, error) {
					if order != orderID || id != "r1" {
						t.Fatalf("bad refund lookup scope: %d, %s", order, id)
					}
					return providerRefund(id, f.payment.PaymentID, status, 517500), nil
				}
				f.provider.receipts = func(_ int64, filter ListFilter) (Fields, error) {
					if filter.RefundID != "r1" || filter.PaymentID != "" || filter.Limit != 100 {
						t.Fatalf("bad receipt filter: %+v", filter)
					}
					if filter.Cursor == "" {
						next := "next"
						return page(&next, fields(map[string]any{"type": "refund", "refund_id": "r1", "status": succeeded})), nil
					}
					valid := map[string]any{
						"id": "receipt-r1", "type": "refund", "status": receiptStatus, "fiscal_document_number": "123",
						"items": []map[string]any{{"description": "Refunded item", "quantity": 3, "amount": receiptAmount{"1725.00", "RUB"}, "vat_code": 1}},
					}
					wrongRefund, wrongPayment, wrongTotal := maps.Clone(valid), maps.Clone(valid), maps.Clone(valid)
					wrongRefund["refund_id"], wrongRefund["status"] = "other-refund", succeeded
					wrongPayment["payment_id"], wrongPayment["status"] = "other-payment", succeeded
					wrongTotal["items"], wrongTotal["status"] = []map[string]any{
						{"description": "Refunded item", "quantity": 2, "amount": receiptAmount{"1725.00", "RUB"}, "vat_code": 1},
					}, succeeded
					return page(nil, fields(wrongRefund), fields(wrongPayment), fields(wrongTotal), fields(valid)), nil
				}
				router := make(tickRouter)
				RegisterPoller(router, f.Service)
				tick := func() {
					t.Helper()
					if err := router["refunds"](t.Context()); err != nil {
						t.Fatal(err)
					}
				}
				tick()
				if len(f.notices("refund_status")) != 0 {
					t.Fatal("pending emitted terminal status")
				}
				status = outcome
				tick()
				if len(f.notices("refund_status")) != 2 || len(f.notices("refund_receipt")) != 0 {
					t.Fatal("terminal refund and pending receipt were not handled independently")
				}
				receiptStatus = receiptOutcome
				tick()
				tick()
				if len(f.notices("refund_status")) != 2 {
					t.Fatal("duplicate refund status notice")
				}
				for _, notice := range f.notices("refund_status") {
					parts, _ := RenderNotification(notice)
					if !strings.Contains(parts[0].Text, "Претензия №1. Возврат 5 175 ₽") ||
						strings.Contains(parts[0].Text, "Предлагаем возврат") {
						t.Fatalf("wrong refund text: %+v", parts)
					}
				}
				saved := f.db.refunds[1]
				if outcome == canceled {
					if saved.ReceiptStatus != noRefundReceipt || len(f.notices("refund_receipt")) != 0 {
						t.Fatalf("canceled refund got a receipt: %+v", saved)
					}
				} else {
					notices := f.notices("refund_receipt")
					if saved.ReceiptStatus != receiptOutcome || len(notices) != 2 {
						t.Fatalf("missing or repeated final receipt: %+v, %+v", saved, notices)
					}
					parts, _ := RenderNotification(notices[0])
					if !strings.Contains(parts[0].Text, "Фискальный документ №123.") {
						t.Fatalf("fiscal number lost: %+v", parts)
					}
				}
			})
		}
	}
}

func TestRefundRecoveryMatchesIdentityAmountDescriptionAndTime(t *testing.T) {
	for _, variant := range []string{"unknown", "interrupted", "legacy", "ambiguous", "outside window", "repeated cursor", "minute precision", "no offset"} {
		t.Run(variant, func(t *testing.T) {
			f := setup(t)
			id := f.submit(t, 20)
			f.rules.send = func(RefundCommand, RefundOp) (Fields, error) {
				if variant == "interrupted" {
					return nil, context.Canceled
				}
				return nil, &GuardViolation{Reason: unknown}
			}
			_, err := f.Approve(t.Context(), id, 1, ownerAction(21), false, nil)
			operation := f.db.refunds[1]
			if variant == "interrupted" {
				if !errors.Is(err, context.Canceled) || operation.Status != reserved {
					t.Fatalf("interruption did not preserve reservation: %v, %+v", err, operation)
				}
				// A fresh reservation is never sent to history.
				f.provider.refunds = func(int64, ListFilter) (Fields, error) {
					t.Fatal("fresh reservation was polled")
					return nil, nil
				}
				if err := f.PollRefunds(t.Context()); err != nil {
					t.Fatal(err)
				}
				operation.CreatedAt = f.at.Add(-11 * time.Minute)
				f.db.refunds[1] = operation
			} else {
				requireReason(t, err, unknown)
			}
			consent := f.db.approvals[operation.ApprovalID]
			if variant == "legacy" {
				consent.Details = withFields(consent.Details, nil)
				delete(consent.Details, "refund_description_sent")
				f.db.approvals[consent.ID] = consent
			}
			description := refundDescription(consent.Details)
			sentAt := operation.CreatedAt.Add(-refundClockSkew)
			if variant == "outside window" {
				sentAt = sentAt.Add(-time.Second)
			}
			stamp := isoDateTime(sentAt)
			if variant == "minute precision" {
				stamp = operation.CreatedAt.In(time.FixedZone("MSK", 3*60*60)).Format("2006-01-02T15:04-07:00")
			}
			if variant == "no offset" {
				stamp = operation.CreatedAt.Format("2006-01-02T15:04")
			}
			match := withFields(providerRefund("r1", f.payment.PaymentID, succeeded, 517500), map[string]any{
				"created_at": stamp, "description": description,
			})
			var listCalls []ListFilter
			f.provider.refunds = func(order int64, filter ListFilter) (Fields, error) {
				if order != orderID || filter.PaymentID != f.payment.PaymentID || filter.Limit != 100 ||
					filter.CreatedAtGTE != isoDateTime(operation.CreatedAt.Add(-refundClockSkew)) ||
					filter.CreatedAtLTE != isoDateTime(operation.CreatedAt.Add(refundMatchWindow)) {
					t.Fatalf("wrong recovery filters: %+v", filter)
				}
				listCalls = append(listCalls, filter)
				if filter.Cursor == "" || variant == "repeated cursor" {
					next := "next"
					return page(&next,
						withFields(match, map[string]any{"id": "r2", "amount": receiptAmount{"1.00", "RUB"}}),
						withFields(match, map[string]any{"id": "r3", "description": "другой"}),
						withFields(match, map[string]any{"id": "r4", "payment_id": "wrong"}),
						withFields(match, map[string]any{"id": "r5", "created_at": isoDateTime(f.at.Add(time.Hour))}),
					), nil
				}
				if variant == "ambiguous" {
					return page(nil, match, withFields(match, map[string]any{"id": "r6"})), nil
				}
				return page(nil, match), nil
			}
			f.provider.refund = func(_ int64, providerID string) (Fields, error) {
				if providerID != "r1" {
					t.Errorf("wrong matched refund: %s", providerID)
				}
				return match, nil
			}
			for range 2 {
				if err := f.PollRefunds(t.Context()); err != nil {
					t.Fatal(err)
				}
			}
			saved := f.db.refunds[1]
			manual := f.notices("refund_manual")
			if variant == "ambiguous" || variant == "outside window" || variant == "repeated cursor" || variant == "no offset" {
				if saved.RefundID != "" || saved.Status != unknown || len(manual) != 1 || manual[0].Recipient != ownerID {
					t.Fatalf("uncertain recovery attempted to link: %+v, %+v", saved, manual)
				}
			} else if saved.RefundID != "r1" || saved.Status != succeeded || len(manual) != 0 || len(f.notices("refund_status")) != 2 {
				t.Fatalf("match was not recovered: %+v, %+v", saved, manual)
			}
			if len(listCalls) < 2 || listCalls[1].Cursor != "next" || f.rules.sends.Load() != 1 {
				t.Fatalf("wrong number of recovery calls or duplicate send: %+v", listCalls)
			}
		})
	}
}

func TestMalformedRefundPageAndInvalidStatusesAreIsolated(t *testing.T) {
	for _, bad := range []string{"expired", "paid", "waiting_for_capture"} {
		t.Run(bad, func(t *testing.T) {
			f := setup(t)
			f.db.approvals[1] = Approval{ID: 1, OrderID: orderID, Details: Fields{}}
			f.db.refunds[1] = RefundOp{ID: 1, OrderID: orderID, PaymentOpID: paymentID, ApprovalID: 1, Status: unknown, Amount: 1}
			f.db.refunds[2] = RefundOp{ID: 2, OrderID: orderID, PaymentOpID: paymentID, ApprovalID: 1, Status: pending, Amount: 1, RefundID: "good"}
			f.db.refunds[3] = RefundOp{ID: 3, OrderID: orderID, PaymentOpID: paymentID, ApprovalID: 1, Status: pending, Amount: 1, RefundID: "bad"}
			f.provider.refunds = func(int64, ListFilter) (Fields, error) {
				return fields(map[string]any{"items": []string{"bad"}}), nil
			}
			f.provider.refund = func(_ int64, id string) (Fields, error) {
				status := succeeded
				if id == "bad" {
					status = bad
				}
				return providerRefund(id, f.payment.PaymentID, status, 1), nil
			}
			if err := f.PollRefunds(t.Context()); err != nil {
				t.Fatal(err)
			}
			if f.db.refunds[1].Status != unknown || f.db.refunds[2].Status != succeeded || f.db.refunds[3].Status != pending {
				t.Fatalf("bad response corrupted other operations: %+v", f.db.refunds)
			}
		})
	}
}

func TestProviderRefundCannotLinkToTwoLegacyReservations(t *testing.T) {
	f := setup(t)
	for _, i := range []int64{1, 2} {
		f.db.approvals[i] = Approval{ID: i, OrderID: orderID, Details: Fields{}}
		f.db.refunds[i] = RefundOp{
			ID: i, OrderID: orderID, PaymentOpID: paymentID, ApprovalID: i,
			Status: unknown, Amount: 517500, CreatedAt: f.at, Key: fmt.Sprint(i),
		}
	}
	f.provider.refunds = func(int64, ListFilter) (Fields, error) {
		return page(nil, withFields(providerRefund("same-refund", f.payment.PaymentID, succeeded, 517500), map[string]any{
			"created_at": isoDateTime(f.at), "description": "Возврат по заказу",
		})), nil
	}
	if err := f.PollRefunds(t.Context()); err != nil {
		t.Fatal(err)
	}
	keys := make([]string, 0, 2)
	for _, n := range f.notices("refund_manual") {
		keys = append(keys, n.Key)
	}
	slices.Sort(keys)
	if f.db.refunds[1].RefundID != "" || f.db.refunds[2].RefundID != "" ||
		!slices.Equal(keys, []string{"10:refund_manual:1:303", "10:refund_manual:2:303"}) {
		t.Fatalf("linked ambiguous legacy refund: %+v, %v", f.db.refunds, keys)
	}
}
