package claims

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"strings"
	"testing"
	"time"
)

func TestInvestigationUsesScopedReadOnlyEvidence(t *testing.T) {
	f := setup(t)
	var transcript []ChatMessage
	calls := 0
	f.llm = llmFunc(func(ctx context.Context, messages []ChatMessage, tools []Tool) (Turn, error) {
		calls++
		var names []string
		for _, tool := range tools {
			names = append(names, tool.Function.Name)
			if field[bool](tool.Function.Parameters, "additionalProperties") || tool.Type != "function" {
				t.Fatalf("unexpected tool: %+v", tool)
			}
		}
		if !slices.Equal(names, []string{"get_order", "get_warranty", "get_payment", "get_refunds_list", "get_receipts"}) {
			t.Fatalf("unexpected tools: %v", names)
		}
		transcript = slices.Clone(messages)
		return scriptedLLM(nil)(ctx, messages, tools)
	})
	var filters []ListFilter
	for _, read := range []*func(int64, ListFilter) (Fields, error){&f.provider.refunds, &f.provider.receipts} {
		original := *read
		*read = func(order int64, filter ListFilter) (Fields, error) {
			filters = append(filters, filter)
			if order != orderID {
				t.Errorf("unexpected order %d", order)
			}
			return original(order, filter)
		}
	}
	id := f.submit(t, 20)
	if f.submit(t, 20) != id || calls != 3 || f.rules.sends.Load() != 0 {
		t.Fatalf("duplicate intake repeated work: %d LLM turns, %d sends", calls, f.rules.sends.Load())
	}
	if len(filters) != 2 || filters[0] != (ListFilter{PaymentID: f.payment.PaymentID, Limit: 25}) || filters[1] != filters[0] {
		t.Fatalf("bad filter scope: %+v", filters)
	}
	var results []Fields
	for _, message := range transcript {
		if message.Role == "tool" {
			if strings.Contains(message.Content, "client@example.invalid") || strings.Contains(message.Content, f.payment.PaymentID) {
				t.Fatalf("tool returned private fields: %s", message.Content)
			}
			results = append(results, readJSON[Fields](t, []byte(message.Content)))
		}
	}
	if len(results) != 7 || field[string](results[2], "error") != "Tool is not on the read-only allowlist." ||
		field[string](results[3], "error") == "" || field[string](results[4], "status") != succeeded {
		t.Fatalf("unexpected transcript: %+v", transcript)
	}
	if field[string](f.card(id, 1).Data, "state") != proposed {
		t.Fatal("structured reply was not accepted")
	}
	var denied []string
	for _, a := range f.db.audits {
		if strings.HasPrefix(a.Reason, "claim_tool_") && !a.Allowed {
			denied = append(denied, a.Tool)
		}
	}
	if !slices.Equal(denied, []string{"create_refund", "get_payment"}) {
		t.Fatalf("unexpected denials: %v", denied)
	}
}

func TestInvalidProposalsAndToolBudget(t *testing.T) {
	cases := map[string]map[string]any{
		"extra field":     {"amount": 100},
		"money":           {"client_text": "Вернём 1000 рублей."},
		"fabricated ref":  {"payment_ref": 99999},
		"unseen line":     {"line_indexes": []int{99}},
		"category":        {"warranty_category": "diagnostics"},
		"duplicate line":  {"line_indexes": []int{0, 0}},
		"null index":      {"line_indexes": []any{nil}},
		"bool index":      {"line_indexes": []bool{true}},
		"all as partial":  {"line_indexes": []int{0, 1}},
		"missing indexes": {"line_indexes": nil},
	}
	for name, changes := range cases {
		t.Run(name, func(t *testing.T) {
			f := setup(t)
			f.llm = scriptedLLM(changes)
			id := f.submit(t, 20)
			card := f.card(id, 1)
			parts, _ := RenderNotification(card)
			if field[string](card.Data, "state") != review || parts[0].Keyboard[0][0].Text != "Отклонить" {
				t.Fatalf("expected manual review: %+v", parts)
			}
			if _, err := f.Approve(t.Context(), id, 1, ownerAction(21), false, nil); err == nil || f.rules.sends.Load() != 0 {
				t.Fatalf("manual review was approvable: %v", err)
			}
		})
	}
	t.Run("budget", func(t *testing.T) {
		f := setup(t)
		f.llm = llmFunc(func(context.Context, []ChatMessage, []Tool) (Turn, error) {
			turn := Turn{Calls: make([]ToolCall, maxCalls+1)}
			for i := range turn.Calls {
				turn.Calls[i] = toolCall("get_order", "{}")
			}
			return turn, nil
		})
		id := f.submit(t, 20)
		count := 0
		for _, row := range f.db.audits {
			if row.Reason == "claim_tool_budget" && !row.Allowed {
				count++
			}
		}
		if count != maxCalls+1 || field[string](f.card(id, 1).Data, "state") != review {
			t.Fatalf("unexpected budget handling: %d denials", count)
		}
	})
	t.Run("refund pagination incomplete", func(t *testing.T) {
		f := setup(t)
		f.provider.refunds = func(_ int64, _ ListFilter) (Fields, error) {
			cursor := "next"
			return page(&cursor), nil
		}
		id := f.submit(t, 20)
		if field[string](f.card(id, 1).Data, "state") != review {
			t.Fatal("proposal accepted with an incomplete refund history")
		}
	})
}

func TestRefundLinesPreserveFiscalReceipt(t *testing.T) {
	f := setup(t)
	for _, indexes := range [][]int{nil, {}, {0, 0}, {99}, {-1}} {
		_, _, err := RefundLines(f.payment, indexes)
		requireReason(t, err, "receipt")
	}
	amount, receipt, err := RefundLines(f.payment, []int{0})
	if err != nil || amount != 517500 {
		t.Fatalf("invalid partial amount: %v, %v", amount, err)
	}
	lines, err := receiptItems(receipt)
	if err != nil || len(lines) != 1 {
		t.Fatalf("invalid partial receipt: %s, %v", receipt, err)
	}
	line := readJSON[receiptItem](t, lines[0])
	if line.Quantity != 1 || line.Description != "Масло, 4,5 л" {
		t.Fatalf("folded units changed: %+v", line)
	}
	all, receipt, err := RefundLines(f.payment, []int{0, 1})
	if err != nil || all != f.payment.Amount || string(raw(readJSON[Fields](t, receipt))) != string(raw(readJSON[Fields](t, f.payment.Receipt))) {
		t.Fatalf("full receipt differs: %s (%s), %v", receipt, all, err)
	}
	malformed := f.payment
	malformed.Receipt = []byte(strings.Replace(string(f.payment.Receipt), `"quantity":1`, `"quantity":true`, 1))
	_, _, err = RefundLines(malformed, []int{0})
	requireReason(t, err, "receipt")
}

func TestOwnerConsentIsCommittedAndDuplicateClicksShareRefund(t *testing.T) {
	f := setup(t)
	id := f.submit(t, 20)
	notice := f.card(id, 1)
	parts, _ := RenderNotification(notice)
	if len(parts) != 1 || parts[0].Keyboard[0][0].CallbackData != "claim:approve:1:1:30" ||
		!strings.Contains(parts[0].Text, "Платёж №30 · итоговый ремонт · оплачен 2026-12-06") {
		t.Fatalf("unexpected proposal card: %+v", parts)
	}
	if _, err := f.Approve(t.Context(), id, 1, actorAction(clientID, 21, "подтверждаю"), false, nil); err == nil {
		t.Fatal("client approved refund")
	}
	send := f.rules.send
	f.rules.send = func(c RefundCommand, op RefundOp) (Fields, error) {
		err := f.db.Transaction(t.Context(), func(tx Tx) error {
			consent, err := mustRow(tx.Approval(c.ApprovalID))
			if err != nil {
				return err
			}
			stored, err := mustRow(tx.Refund(op.ID))
			if err != nil {
				return err
			}
			if consent.MessageID < 22 || consent.EventKey != "claim:1:1" || field[int64](consent.Details, "claim_id") != id ||
				consent.Text != "Подтверждаю" || consent.ID != stored.ApprovalID || stored.Key == "" {
				return fmt.Errorf("stored consent or reservation differs: %+v, %+v", consent, stored)
			}
			return nil
		})
		if err != nil {
			return nil, err
		}
		return send(c, op)
	}
	type output struct {
		data Fields
		err  error
	}
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	results := make(chan output, 2)
	start := make(chan struct{})
	for _, msg := range []int64{22, 23} {
		go func() {
			<-start
			result, err := f.Approve(ctx, id, 1, ownerAction(msg), false, nil)
			results <- output{result, err}
		}()
	}
	close(start)
	a, b := <-results, <-results
	if a.err != nil || b.err != nil || field[string](a.data, "id") != "refund-1" ||
		field[string](b.data, "id") != "refund-1" || f.rules.sends.Load() != 1 || len(f.db.approvals) != 2 {
		t.Fatalf("duplicate approval did not converge: %+v, %+v, %d sends", a, b, f.rules.sends.Load())
	}
}

func TestOwnerChangesPaymentAndLines(t *testing.T) {
	f := setup(t)
	id := f.submit(t, 20)
	second := f.payment
	second.ID, second.PaymentID, second.Purpose = 31, "second-payment", "extra"
	paid := f.at.AddDate(0, 0, -1)
	second.ProviderPaidAt = &paid
	f.db.payments[second.ID] = second
	choices, err := f.PaymentChoices(t.Context(), id, ownerID, 1)
	if err != nil || len(choices) != 2 || choices[0].ID != second.ID || !strings.Contains(choices[0].Label, "2026-12-05") {
		t.Fatalf("unexpected payment choices: %+v, %v", choices, err)
	}
	if err := f.SelectPayment(t.Context(), id, 1, ownerAction(21), second.ID); err != nil {
		t.Fatal(err)
	}
	items, selected, err := f.Editable(t.Context(), id, ownerID, 2)
	if err != nil || len(items) != 2 || selected == nil || len(selected) != 0 {
		t.Fatalf("selection not reset: %v, %v", selected, err)
	}
	if err := f.Change(t.Context(), id, 2, ownerAction(22), []int{1}); err != nil {
		t.Fatal(err)
	}
	for _, version := range []int{1, 3} {
		original := f.payment.ID
		if _, err := f.Approve(t.Context(), id, version, ownerAction(23), true, &original); err == nil {
			t.Fatalf("approved wrong payment/card version %d", version)
		}
	}
	card := f.card(id, 3)
	parts, _ := RenderNotification(card)
	if field[string](card.Data, "amount") != "7800.00" || !field[bool](card.Data, "exceeds_threshold") ||
		field[string](card.Data, "warranty_category") != "labor" || parts[0].Keyboard[0][0].CallbackData != "claim:exception:1:3:31" {
		t.Fatalf("bad changed proposal: %+v", parts)
	}
	result, err := f.Approve(t.Context(), id, 3, ownerAction(24), true, &second.ID)
	if err != nil || field[string](result, "payment_id") != second.PaymentID {
		t.Fatalf("selected payment did not receive refund: %v, %v", result, err)
	}
	consent := f.db.approvals[2]
	if field[int64](consent.Details, "payment_op_id") != second.ID || !slices.Equal(field[[]int](consent.Details, "line_indexes"), []int{1}) {
		t.Fatalf("wrong recorded consent: %+v", consent)
	}
}

func TestWarrantyCoverageAcrossLinesAndExtraCompletion(t *testing.T) {
	for _, hasDate := range []bool{true, false} {
		t.Run(fmt.Sprint(hasDate), func(t *testing.T) {
			f := setup(t)
			f.llm = scriptedLLM(map[string]any{"decision": refundFull, "line_indexes": []int{}})
			p := f.payment
			p.Purpose = "extra"
			f.db.payments[p.ID] = p
			if hasDate {
				f.db.completions[p.MasterApprovalID] = f.at.AddDate(0, 0, -100)
			}
			id := f.submit(t, 20)
			notice := f.card(id, 1)
			line := field[map[string]lineWarranty](notice.Data, "line_warranties")
			if hasDate {
				if line["0"].Within == nil || !*line["0"].Within || line["1"].Within == nil || *line["1"].Within {
					t.Fatalf("incorrect per-line warranty: %+v", line)
				}
			} else if line["0"].Within != nil || line["1"].Within != nil {
				t.Fatalf("unknown completion was treated as known: %+v", line)
			}
			if _, err := f.Approve(t.Context(), id, 1, ownerAction(21), false, nil); err == nil || !strings.Contains(err.Error(), "Явно подтвердите") {
				t.Fatalf("ordinary approval handled exception: %v", err)
			}
			result, err := f.Approve(t.Context(), id, 1, ownerAction(22), true, nil)
			amount, _ := parseAmount(result["amount"])
			if err != nil || amount != f.payment.Amount || !field[bool](f.db.approvals[2].Details, "warranty_exception") {
				t.Fatalf("exception failed: %v, %v", result, err)
			}
		})
	}
}

func TestNonMoneyDecisionsAndOwnerRejection(t *testing.T) {
	for _, decision := range []string{redo, reject, "owner_reject"} {
		t.Run(decision, func(t *testing.T) {
			f := setup(t)
			if decision != "owner_reject" {
				f.llm = scriptedLLM(map[string]any{"decision": decision, "payment_ref": nil, "line_indexes": []int{}})
			}
			id := f.submit(t, 20)
			if decision == "owner_reject" {
				if err := f.Reject(t.Context(), id, 1, ownerAction(21)); err != nil {
					t.Fatal(err)
				}
				if _, err := f.Approve(t.Context(), id, 1, ownerAction(22), false, nil); err == nil {
					t.Fatal("rejected claim was approvable")
				}
			} else {
				for _, msg := range []int64{21, 22} {
					if result, err := f.Approve(t.Context(), id, 1, ownerAction(msg), false, nil); err != nil || result != nil {
						t.Fatalf("non-money decision invoked refund: %v, %v", result, err)
					}
				}
			}
			notices := f.notices("claim_resolution")
			if len(notices) != 1 || notices[0].Recipient != clientID || f.rules.sends.Load() != 0 || len(f.db.approvals) != 1 {
				t.Fatalf("unexpected decision side effects: %+v", notices)
			}
		})
	}
}

func TestReopensOnlyBeforeReservationAndExpiresConsent(t *testing.T) {
	f := setup(t)
	id := f.submit(t, 20)
	f.rules.beforeSend = func(RefundCommand) error { return &GuardViolation{Reason: "refund_balance"} }
	_, err := f.Approve(t.Context(), id, 1, ownerAction(21), false, nil)
	requireReason(t, err, "refund_balance")
	if field[string](f.card(id, 2).Data, "state") != review || f.db.approvals[2].ValidUntil == nil {
		t.Fatal("claim was not reopened or old consent stayed active")
	}
	if _, err := f.Approve(t.Context(), id, 1, ownerAction(22), false, nil); err == nil || !strings.Contains(err.Error(), "изменилось") {
		t.Fatalf("stale card accepted: %v", err)
	}
	f.rules.beforeSend = nil
	if err := f.Change(t.Context(), id, 2, ownerAction(23), []int{1}); err != nil {
		t.Fatal(err)
	}
	f.rules.send = func(RefundCommand, RefundOp) (Fields, error) { return nil, &GuardViolation{Reason: unknown} }
	for _, msg := range []int64{24, 25} {
		_, err = f.Approve(t.Context(), id, 3, ownerAction(msg), false, nil)
		requireReason(t, err, unknown)
	}
	if f.rules.sends.Load() != 1 || f.db.approvals[3].ValidUntil != nil ||
		field[string](f.db.approvals[id].Details, "state") != approved || f.db.refunds[1].ApprovalID != 3 {
		t.Fatalf("unknown send was reopened or repeated: %+v, %+v", f.db.approvals, f.db.refunds)
	}
}

func TestConcurrentClaimsCannotReturnReservedLine(t *testing.T) {
	f := setup(t)
	first, second := f.submit(t, 20), f.submit(t, 21)
	entered, release := make(chan struct{}), make(chan struct{})
	send := f.rules.send
	f.rules.send = func(c RefundCommand, row RefundOp) (Fields, error) {
		close(entered)
		<-release
		return send(c, row)
	}
	finished := make(chan error, 1)
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	go func() {
		_, err := f.Approve(ctx, first, 1, ownerAction(22), false, nil)
		finished <- err
	}()
	defer close(release)
	select {
	case <-entered:
	case err := <-finished:
		t.Fatalf("first refund failed before send: %v", err)
	case <-ctx.Done():
		t.Fatal(ctx.Err())
	}
	_, err := f.Approve(ctx, second, 1, ownerAction(23), false, nil)
	requireReason(t, err, "refund_lines")
	if f.rules.sends.Load() != 1 || field[string](f.card(second, 2).Data, "state") != review {
		t.Fatal("overlap did not return to review")
	}
	// Let the first transaction finish before the fixture and test context end.
	release <- struct{}{}
	if err := <-finished; err != nil {
		t.Fatal(err)
	}
}

func TestGuardDenialFromPreviewPersistsAuditAndNotice(t *testing.T) {
	f := setup(t)
	id := f.submit(t, 20)
	f.rules.preview = func(tx Tx, p Payment, _ Money, _ []int) error {
		err := notify(tx, p.OrderID, ownerID, "external_refund_review", "payment-refund-owner", fields(map[string]any{
			"refund_id": "external", "payment_op_id": p.ID,
		}))
		if err != nil {
			return err
		}
		return &GuardViolation{Reason: "refund_external_review"}
	}
	err := f.Change(t.Context(), id, 1, ownerAction(21), []int{1})
	requireReason(t, err, "refund_external_review")
	audit := f.db.audits[len(f.db.audits)-1]
	notices := f.notices("external_refund_review")
	if len(notices) != 1 || audit.Tool != "refund_preview" || audit.Allowed ||
		audit.Reason != "refund_external_review" || field[int](f.db.approvals[id].Details, "version") != 1 {
		t.Fatalf("denial side effects disappeared: %+v, %+v", notices, audit)
	}
}

func TestRefundUsesCurrentBalanceAndExistingReservations(t *testing.T) {
	for _, variant := range []string{pending, unknown, succeeded, canceled, "external lines", "provider payment changed"} {
		t.Run(variant, func(t *testing.T) {
			f := setup(t)
			id := f.submit(t, 20)
			expected := "refund_lines"
			switch variant {
			case "external lines", "provider payment changed":
				if variant == "provider payment changed" {
					expected = "refund_payment"
				}
				f.rules.beforeSend = func(RefundCommand) error { return &GuardViolation{Reason: expected} }
			default:
				f.db.approvals[2] = Approval{ID: 2, OrderID: orderID, Type: ownerRefundType,
					Details: fields(map[string]any{"line_indexes": []int{0}})}
				f.db.refunds[1] = RefundOp{
					ID: 1, OrderID: orderID, PaymentOpID: paymentID, ApprovalID: 2, Status: variant, Amount: 517500,
				}
			}
			result, err := f.Approve(t.Context(), id, 1, ownerAction(21), false, nil)
			if variant == canceled {
				if err != nil || field[string](result, "status") != succeeded || f.rules.sends.Load() != 1 {
					t.Fatalf("canceled reservation blocked refund: %+v, %v", result, err)
				}
				return
			}
			requireReason(t, err, expected)
			if f.rules.sends.Load() != 0 || field[string](f.card(id, 2).Data, "state") != review {
				t.Fatal("stale proposal proceeded to send or remained approved")
			}
		})
	}
}

func TestSameMessageCannotOpenClaimsOnTwoOrders(t *testing.T) {
	f := setup(t)
	order := f.db.orders[orderID]
	order.ID++
	f.db.orders[order.ID] = order
	f.db.assets[order.ID] = "Hyundai"
	f.llm = nil
	choices, err := f.Choices(t.Context(), clientID, "Проблема по заказу №11")
	if err != nil || !slices.Equal(choices, []OrderChoice{{order.ID, "Hyundai"}}) {
		t.Fatalf("explicit order choice differs: %+v, %v", choices, err)
	}
	if _, err := f.Choices(t.Context(), clientID, "Проблема по заказу #777"); err == nil {
		t.Fatal("accepted an unavailable explicit order")
	}
	if refs := referencedOrders("предзаказ 5, заказ ١٢, №12345678901, #2а, №3"); len(refs) != 2 || !refs[12] || !refs[3] {
		t.Fatalf("incorrect Unicode boundaries: %v", refs)
	}
	action := actorAction(clientID, 20, "Снова стучит")
	start, results := make(chan struct{}), make(chan error, 2)
	for _, id := range []int64{orderID, order.ID} {
		go func() {
			<-start
			_, err := f.Submit(t.Context(), id, action)
			results <- err
		}()
	}
	close(start)
	successes := 0
	for range 2 {
		if err := <-results; err == nil {
			successes++
		} else if !strings.Contains(err.Error(), "уже оформлена") {
			t.Fatal(err)
		}
	}
	if successes != 1 || len(f.db.approvals) != 1 || len(f.notices("claim_proposal")) != 1 {
		t.Fatal("expected one claim per incoming Telegram message")
	}
}

func TestLegacyOwnerConsentAndRejectedPaymentMismatch(t *testing.T) {
	f := setup(t)
	id := f.submit(t, 20)
	f.rules.send = func(RefundCommand, RefundOp) (Fields, error) { return nil, &GuardViolation{Reason: unknown} }
	_, err := f.Approve(t.Context(), id, 1, ownerAction(21), false, nil)
	requireReason(t, err, unknown)
	consent := f.db.approvals[2]
	consent.EventKey = fmt.Sprintf("claim:%d", id)
	f.db.approvals[2] = consent
	_, err = f.Approve(t.Context(), id, 1, ownerAction(22), false, nil)
	requireReason(t, err, unknown)
	consent.Details = withFields(consent.Details, map[string]any{"line_indexes": []int{1}})
	f.db.approvals[2] = consent
	_, err = f.Approve(t.Context(), id, 1, ownerAction(23), false, nil)
	var flow FlowError
	if !errors.As(err, &flow) || len(f.db.approvals) != 2 || f.rules.sends.Load() != 1 {
		t.Fatalf("legacy mismatch was not blocked: %v", err)
	}
}

func TestReceiptSubstringStrictJSON(t *testing.T) {
	f := setup(t)
	receipt := readJSON[Fields](t, f.payment.Receipt)
	items := field[[]json.RawMessage](receipt, "items")
	items[1] = json.RawMessage(`{"invalid":"unselected"}`)
	f.payment.Receipt = raw(withFields(receipt, map[string]any{"items": items}))
	if _, _, err := RefundLines(f.payment, []int{0}); err != nil {
		t.Fatalf("unselected receipt position affected the refund: %v", err)
	}
}
