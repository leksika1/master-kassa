package extrawork

import (
	"context"
	"fmt"
	"reflect"
	"sort"
	"strings"
	"sync"
	"testing"
)

type pollerFake struct {
	tick          func(context.Context) error
	hooks         PaymentHooks
	name, purpose string
}

func TestReofferCompletedExtraRequiresFreshLinkConsent(t *testing.T) {
	f := newFixture(t)
	f.order(1, "1000", true)
	draftID := f.propose(1, "coolant", approved)
	must(t, f.s.SetLimit(f.ctx, 1, f.act(clientTG, "separate approval"), LimitChange{}))
	f.guard.denial = &GuardViolation{Reason: "limit"}
	_, err := f.s.Complete(f.ctx, 1, draftID, f.act(masterID, "completed"))
	must(t, err)
	f.guard.denial = nil
	draft := f.store.data.approvals[draftID]
	first := OfferRef{OrderID: 1, DraftID: draftID, Version: draft.Details.id("offer_version")}
	result, err := f.s.Reply(f.ctx, first, f.act(clientTG, "refused"), no, 0)
	must(t, err)
	if result != no || len(f.guard.charges) != 0 {
		t.Fatalf("refusal booked a charge: %s, %+v", result, f.guard.charges)
	}
	must(t, f.s.ReofferPayment(f.ctx, first, f.act(masterID, "reoffer")))
	err = f.s.ReofferPayment(f.ctx, first, f.act(masterID, "stale reoffer"))
	wantError(t, err, "Запрос уже изменился")
	_, err = f.s.Reply(f.ctx, first, f.act(clientTG, "stale consent"), yes, 0)
	wantError(t, err, "уже обработан")
	fresh := first
	fresh.Version++
	_, err = f.s.Reply(f.ctx, fresh, f.act(clientTG, "fresh consent"), yes, 0)
	must(t, err)
	if len(f.guard.charges) != 1 || f.guard.charges[0].Mode != linkMode {
		t.Fatalf("fresh confirmation must create one link: %+v", f.guard.charges)
	}
}

func (p *pollerFake) Tick(name string, fn func(context.Context) error) { p.name, p.tick = name, fn }
func (p *pollerFake) PaymentHooks(purpose string, hooks PaymentHooks) {
	p.purpose, p.hooks = purpose, hooks
}

func (f *fixture) payments() []Payment {
	var rows []Payment
	for _, p := range f.store.data.payments {
		rows = append(rows, p)
	}
	sort.Slice(rows, func(i, j int) bool { return rows[i].ID < rows[j].ID })
	return rows
}

func (f *fixture) pollPayment(poller pollerFake, operation Payment, update func(*Payment), payment map[string]any) {
	f.t.Helper()
	update(&operation)
	must(f.t, f.store.InTx(f.ctx, func(port Tx) error {
		tx := port.(*memoryTx)
		order, err := tx.LockedOrder(f.ctx, operation.OrderID)
		if err != nil {
			return err
		}
		client := tx.clients[order.ClientID]
		tx.payments[operation.ID] = operation
		if operation.Status == "canceled" {
			handled, err := poller.hooks.Failed(f.ctx, tx, *order, client, operation)
			if err == nil && !handled {
				return fmt.Errorf("cancellation for extra payment %d not handled", operation.ID)
			}
			return err
		}
		if operation.Status != "succeeded" {
			return nil
		}
		if payment != nil {
			if err := poller.hooks.Succeeded(f.ctx, tx, client, operation, payment); err != nil {
				return err
			}
		}
		handled, err := poller.hooks.Receipt(f.ctx, tx, *order, client, operation)
		if err == nil && handled == (operation.ReceiptStatus == "succeeded") {
			return fmt.Errorf("receipt %q unexpected handled=%v", operation.ReceiptStatus, handled)
		}
		return err
	}))
}

func TestCardCancellationLinkAndFreshRetryKeepLimit(t *testing.T) {
	f := newFixture(t)
	f.order(1, "1000", true)
	draftID := f.propose(1, "coolant", approved)
	f.guard.nextStatus = "pending"
	result, err := f.s.Complete(f.ctx, 1, draftID, f.act(masterID, "finished"))
	must(t, err)
	if result.Status != "pending" {
		t.Fatal(result)
	}
	var poller pollerFake
	RegisterPoller(&poller, f.s)
	if poller.name != "extra_payments" || poller.purpose != PurposeExtra {
		t.Fatal(poller.name, poller.purpose)
	}
	must(t, poller.tick(f.ctx))
	if len(f.payments()) != 1 {
		t.Fatal("pending charge created a fallback")
	}
	card := f.payments()[0]
	confirmedCanceled := func(p *Payment) { p.Status = "canceled" }
	f.pollPayment(poller, card, confirmedCanceled, nil)
	f.pollPayment(poller, card, confirmedCanceled, nil)
	must(t, poller.tick(f.ctx))
	must(t, poller.tick(f.ctx))
	rows := f.payments()
	if len(rows) != 2 || rows[1].Mode != linkMode || rows[1].LimitConsentID != card.LimitConsentID || card.LimitConsentID == 0 ||
		!reflect.DeepEqual(f.guard.charges[0].Receipt, f.guard.charges[1].Receipt) {
		t.Fatalf("bad fallback: %+v", rows)
	}
	link := rows[1]
	source := f.store.data.approvals[card.ApprovalID]
	fallback := f.store.data.approvals[link.ApprovalID]
	if fallback.Details.id("derived_from") != source.ID || fallback.Details.id("canceled_card_id") != card.ID ||
		fallback.RawText != source.RawText || fallback.MessageID != source.MessageID || fallback.Details.text("classification") != "limit" {
		t.Fatalf("fallback evidence = %+v", fallback)
	}
	if n := f.store.data.notices[fmt.Sprintf("1:checkout:%d", link.ID)]; n.Data.text("amount") != "700.00" || n.Recipient != clientTG {
		t.Fatalf("checkout notice = %+v", n)
	}
	f.balance(1, "300")
	err = f.store.InTx(f.ctx, func(tx Tx) error { return CheckClose(f.ctx, tx, 1) })
	wantError(t, err, "после оплаты согласованных допработ")
	f.pollPayment(poller, link, confirmedCanceled, nil)
	must(t, poller.tick(f.ctx))
	if len(f.payments()) != 2 {
		t.Fatal("canceled link was retried without a client action")
	}
	key := fmt.Sprintf("1:extra_work:canceled-link:%d:0", link.ID)
	_, markup, handled, err := RenderNotice(f.store.data.notices[key])
	must(t, err)
	if !handled || markup.InlineKeyboard[0][0].CallbackData != fmt.Sprintf("mk:x_retry:1:%d", link.ID) {
		t.Fatalf("retry markup: %+v", markup)
	}
	action := f.act(clientTG, "Получить новую ссылку на оплату допработ")
	_, err = f.s.RetryLink(f.ctx, 1, link.ID, action)
	must(t, err)
	_, err = f.s.RetryLink(f.ctx, 1, link.ID, action)
	must(t, err)
	_, err = f.s.RetryLink(f.ctx, 1, link.ID, f.act(clientTG, "Try stale link"))
	wantError(t, err, "более свежий")
	rows = f.payments()
	if len(rows) != 3 || rows[2].LimitConsentID != card.LimitConsentID {
		t.Fatalf("retry payments = %+v", rows)
	}
	f.pollPayment(poller, rows[2], func(p *Payment) { p.Status, p.ReceiptStatus = "succeeded", "succeeded" }, nil)
	must(t, f.store.InTx(f.ctx, func(tx Tx) error { return CheckClose(f.ctx, tx, 1) }))
	f.balance(1, "300")
	f.propose(1, "coolant", awaiting)
}

func TestNoCardAndReceiptStatusNotices(t *testing.T) {
	f := newFixture(t)
	f.order(1, "3000", false)
	draft := f.propose(1, "coolant", awaiting)
	outcome, err := f.s.Reply(f.ctx, OfferRef{1, draft, 1}, f.act(clientTG, "Ок."), "", 100)
	must(t, err)
	if outcome != unclear || f.store.data.approvals[draft].Details.text("state") != awaiting {
		t.Fatal(outcome)
	}
	outcome, err = f.s.Reply(f.ctx, OfferRef{1, draft, 1}, f.act(clientTG, "Согласен"), yes, 0)
	must(t, err)
	if outcome != yes || len(f.guard.charges) != 0 {
		t.Fatal(outcome, f.guard.charges)
	}
	_, err = f.s.Complete(f.ctx, 1, draft, f.act(masterID, "finished"))
	must(t, err)
	operation := f.payments()[0]
	if operation.Mode != linkMode || operation.LimitConsentID != 0 {
		t.Fatalf("unexpected charge %+v", operation)
	}
	var poller pollerFake
	RegisterPoller(&poller, f.s)
	for _, status := range []string{"pending", "pending", "canceled", "canceled"} {
		f.pollPayment(poller, operation, func(p *Payment) { p.Status, p.ReceiptStatus = "succeeded", status }, nil)
	}
	for status, phrase := range map[string]string{"pending": "Проверяем регистрацию чека.", "canceled": "ЮKassa сообщила об ошибке регистрации чека."} {
		key := fmt.Sprintf("1:extra_work:extra-receipt:%d:%s:0", operation.ID, status)
		text := f.store.data.notices[key].Data.text("text")
		if !strings.Contains(text, phrase) || !strings.Contains(text, "Антифриз") {
			t.Fatalf("receipt notice %s: %q", status, text)
		}
	}
	if n := f.store.data.notices[fmt.Sprintf("1:receipt_failed:%d", operation.ID)]; n.Recipient != masterID {
		t.Fatalf("receipt failure not reported to the master: %+v", n)
	}
	must(t, poller.tick(f.ctx))
	if len(f.payments()) != 1 {
		t.Fatal("failed fiscal receipt triggered another charge")
	}
	f.balance(1, "3000")
}

func TestUnknownPaymentNeverFallsBack(t *testing.T) {
	f := newFixture(t)
	f.order(1, "1000", true)
	draft := f.propose(1, "coolant", approved)
	f.guard.nextStatus = "unknown"
	for range 2 {
		_, err := f.s.Complete(f.ctx, 1, draft, f.act(masterID, "finished"))
		wantError(t, err, "Нужна сверка")
		must(t, f.s.RecoverPayments(f.ctx))
	}
	if len(f.guard.charges) != 1 || f.payments()[0].Status != "unknown" || f.store.data.approvals[draft].Details.text("state") != done {
		t.Fatal("unknown outcome changed payment path")
	}
	f.balance(1, "300")
}

func TestCanceledCardAfterLimitRevocationRequiresNewConsent(t *testing.T) {
	f := newFixture(t)
	f.order(1, "1000", true)
	draft := f.propose(1, "coolant", approved)
	f.guard.nextStatus = "pending"
	_, err := f.s.Complete(f.ctx, 1, draft, f.act(masterID, "finished"))
	must(t, err)
	previousConsent := f.store.data.approvals[draft].Details.id("accepted_consent_id")
	must(t, f.s.SetLimit(f.ctx, 1, f.act(clientTG, "only after separate approval"), LimitChange{}))
	var poller pollerFake
	RegisterPoller(&poller, f.s)
	f.pollPayment(poller, f.payments()[0], func(p *Payment) { p.Status = "canceled" }, nil)
	must(t, poller.tick(f.ctx))
	if len(f.payments()) != 1 || f.store.data.approvals[draft].Details.text("state") != awaiting {
		t.Fatal("revoked grant produced an automatic fallback")
	}
	state, err := f.s.Reply(f.ctx, OfferRef{1, draft, 1}, f.act(clientTG, "Согласен"), yes, 0)
	must(t, err)
	current := f.store.data.approvals[draft]
	if state != yes || len(f.payments()) != 2 || f.payments()[1].Mode != linkMode ||
		current.Details.id("consent_id") == previousConsent || current.Details.id("accepted_consent_id") != previousConsent {
		t.Fatalf("unexpected link after consent: %+v", current)
	}
}

func TestChangedCardReofferUsesAcceptedVersion(t *testing.T) {
	f := newFixture(t)
	f.order(1, "50", true)
	id := f.propose(1, "coolant", awaiting)
	f.store.data.methods[1] = SavedMethod{ID: "different", Last4: "2222"}
	state, err := f.s.Reply(f.ctx, OfferRef{1, id, 1}, f.act(clientTG, "Согласен"), yes, 0)
	must(t, err)
	if state != reoffered || f.store.data.approvals[id].Details["accepted_consent_id"] != nil {
		t.Fatal("outdated card reply was counted as accepted")
	}
	_, err = f.s.Reply(f.ctx, OfferRef{1, id, 1}, f.act(clientTG, "Согласен"), yes, 0)
	wantError(t, err, "уже обработан")
	accepted := f.act(clientTG, "Согласен")
	state, err = f.s.Reply(f.ctx, OfferRef{1, id, 2}, accepted, yes, 0)
	must(t, err)
	draft := f.store.data.approvals[id]
	if state != yes || draft.Details.text("mode") != linkMode ||
		f.store.data.approvals[draft.Details.id("accepted_consent_id")].EventKey != accepted.EventKey {
		t.Fatalf("wrong accepted version: %+v", draft)
	}
}

func TestAboveLimitUsesExplicitCardConsent(t *testing.T) {
	f := newFixture(t)
	f.order(1, "50", true)
	draft := f.propose(1, "coolant", awaiting)
	action := f.act(clientTG, "Да, давайте!")
	state, err := f.s.Reply(f.ctx, OfferRef{1, draft, 1}, action, "", 100)
	must(t, err)
	if state != yes || len(f.payments()) != 0 {
		t.Fatal(state, f.payments())
	}
	_, err = f.s.Complete(f.ctx, 1, draft, f.act(masterID, "finished"))
	must(t, err)
	payment := f.payments()[0]
	consent := f.store.data.approvals[payment.ApprovalID]
	if payment.Mode != cardMode || payment.LimitConsentID != 0 || consent.Type != clientExtra ||
		consent.RawText != action.Text || consent.MessageID != action.MessageID || consent.Details.text("payment_method_id") != "card-id" ||
		consent.Details.id("offer_message_id") != 100 {
		t.Fatalf("payment = %+v, consent = %+v", payment, consent)
	}
	f.balance(1, "50")
}

func TestPaymentDenialsAndRecovery(t *testing.T) {
	for _, reason := range []string{"limit", "client", "amount", "receipt", "master", "work", "mode"} {
		t.Run(reason, func(t *testing.T) {
			f := newFixture(t)
			f.order(1, "1000", true)
			id := f.propose(1, "coolant", approved)
			f.guard.denial = &GuardViolation{Reason: reason, Message: "Guard denial " + reason}
			result, err := f.s.Complete(f.ctx, 1, id, f.act(masterID, "finished"))
			if result != nil || len(f.payments()) != 0 {
				t.Fatal("denied charge produced a payment")
			}
			draft := f.store.data.approvals[id]
			if !draft.Details.flag("done") || f.store.data.lines[id][0].Status != done {
				t.Fatal("completion must survive the Guard denial")
			}
			if reason == "limit" || reason == "client" {
				must(t, err)
				if draft.Details.text("state") != awaiting || draft.Details.text("mode") != linkMode {
					t.Fatal(draft)
				}
				f.guard.denial = nil
				_, err = f.s.Reply(f.ctx, OfferRef{1, id, 1}, f.act(clientTG, "Согласен"), yes, 0)
				must(t, err)
				if p := f.payments()[0]; p.Mode != linkMode || p.LimitConsentID == 0 {
					t.Fatal(p)
				}
				return
			}
			wantError(t, err, f.guard.denial.Message)
			if draft.Details.text("state") != needsReview {
				t.Fatal(draft)
			}
			f.guard.denial = nil
			must(t, f.s.RecoverPayments(f.ctx))
			if len(f.payments()) != 0 {
				t.Fatal("review state automatically charged")
			}
			_, err = f.s.Complete(f.ctx, 1, id, f.act(masterID, "reviewed"))
			must(t, err)
		})
	}
}

func TestCompletionAndRecoveryRace(t *testing.T) {
	f := newFixture(t)
	f.order(1, "1000", true)
	draft := f.propose(1, "coolant", approved)
	f.guard.denial = &GuardViolation{Reason: "not_sent", Message: "not sent"}
	_, err := f.s.Complete(f.ctx, 1, draft, f.act(masterID, "finished"))
	wantError(t, err, "not sent")
	f.guard.denial = nil
	replay := f.act(masterID, "finished again")
	var wait sync.WaitGroup
	wait.Go(func() {
		if err := f.s.RecoverPayments(f.ctx); err != nil {
			t.Error(err)
		}
	})
	wait.Go(func() {
		if _, err := f.s.Complete(f.ctx, 1, draft, replay); err != nil {
			t.Error(err)
		}
	})
	wait.Wait()
	var completions int
	for _, a := range f.store.data.approvals {
		if a.Type == completionType {
			completions++
		}
	}
	if len(f.guard.charges) != 1 || completions != 1 {
		t.Fatalf("calls = %d, completions = %d", len(f.guard.charges), completions)
	}
}

func TestSavedMethodAfterOptionalLinkOnly(t *testing.T) {
	f := newFixture(t)
	f.order(1, "0", false)
	must(t, f.store.InTx(f.ctx, func(tx Tx) error {
		client := f.store.data.clients[1]
		link := Payment{Purpose: PurposeExtra, Mode: linkMode, Status: "succeeded"}
		return paymentSucceeded(f.ctx, tx, client, link, map[string]any{"payment_method": map[string]any{
			"id": "card-01", "saved": true, "title": "Bank card *1234",
		}})
	}))
	must(t, f.store.InTx(f.ctx, func(tx Tx) error {
		client := f.store.data.clients[1]
		link := Payment{Purpose: PurposeExtra, Mode: linkMode, Status: "succeeded"}
		return paymentSucceeded(f.ctx, tx, client, link, map[string]any{"payment_method_id": "not-saved", "payment_method": map[string]any{"saved": false}})
	}))
	must(t, f.store.InTx(f.ctx, func(tx Tx) error {
		client := f.store.data.clients[1]
		link := Payment{Purpose: PurposeExtra, Mode: linkMode, Status: "succeeded"}
		return paymentSucceeded(f.ctx, tx, client, link, map[string]any{"payment_method_id": 1234.0, "payment_method": map[string]any{
			"id": "ignored", "saved": true,
		}})
	}))
	if got := f.store.data.methods[1]; got != (SavedMethod{ID: "card-01", Last4: "1234", Title: "Карта *1234"}) {
		t.Fatal(got)
	}
}
