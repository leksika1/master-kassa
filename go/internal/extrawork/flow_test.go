package extrawork

import (
	"context"
	"encoding/json"
	"fmt"
	"reflect"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func TestLimitBeforeCompletionAndExactBoundary(t *testing.T) {
	f := newFixture(t)
	f.order(1, "3100", true)
	f.balance(1, "3100")
	labor := f.propose(1, "labor", approved)
	f.balance(1, "700")
	second := f.propose(1, "coolant", approved)
	f.balance(1, "0")
	third := f.propose(1, "coolant", awaiting)
	if len(f.guard.charges) != 0 {
		t.Fatal("Guard called before completion")
	}
	for _, id := range []int64{labor, second} {
		draft := f.store.data.approvals[id]
		grant := f.store.data.approvals[f.store.data.limits[1].ConsentID]
		reservation := f.store.data.approvals[draft.Details.id("consent_id")]
		if reservation.ID == grant.ID || reservation.Details.id("limit_consent_id") != grant.ID ||
			reservation.Details.text("payment_method_id") != "card-id" || reservation.Details.id("master_approval_id") != draft.Details.id("master_id") ||
			reservation.MessageID != grant.MessageID || reservation.EventKey != fmt.Sprintf("extra-limit:%d", id) || grant.Details["payment_method_id"] != nil {
			t.Fatalf("invalid reservation: %+v", reservation)
		}
		result, err := f.s.Complete(f.ctx, 1, id, f.act(masterID, "Допработы выполнены"))
		must(t, err)
		if result.Status != "succeeded" {
			t.Fatal(result)
		}
	}
	_, err := f.s.Complete(f.ctx, 1, third, f.act(masterID, "Допработы выполнены"))
	wantError(t, err, "Сначала согласуйте")
	if len(f.guard.charges) != 2 || !f.guard.charges[0].Amount.Equal(d("2400")) || !f.guard.charges[1].Amount.Equal(d("700")) {
		t.Fatalf("unexpected charge amounts: %+v", f.guard.charges)
	}
	f.balance(1, "0")
	for _, charge := range f.guard.charges {
		if charge.Mode != cardMode || len(charge.Receipt.Items) != 1 || charge.Receipt.Items[0].PaymentMode != "full_payment" {
			t.Fatalf("unexpected charge: %+v", charge)
		}
	}
}

func TestLimitReservationRaceOnConfirmationReplay(t *testing.T) {
	f := newFixture(t)
	f.order(1, "900", true)
	proposal, err := f.s.Propose(f.ctx, 1, f.act(masterID, "coolant"))
	must(t, err)
	first, second := f.act(masterID, "confirm"), f.act(masterID, "confirm")
	var wait sync.WaitGroup
	for _, action := range []Action{first, second} {
		wait.Go(func() {
			state, err := f.s.Confirm(f.ctx, 1, proposal.DraftID, action)
			if err != nil || state != approved {
				t.Errorf("Confirm = %q, %v", state, err)
			}
		})
	}
	wait.Wait()
	f.balance(1, "200")
	f.propose(1, "coolant", awaiting)
	if len(f.guard.charges) != 0 {
		t.Fatal("unexpected payment")
	}
	var reservations int
	for _, a := range f.store.data.approvals {
		if strings.HasPrefix(a.EventKey, ReservationPrefix) {
			reservations++
		}
	}
	if reservations != 1 {
		t.Fatalf("reservations = %d", reservations)
	}
}

func TestLimitUsedIncludesLegacyAndGroupsAttempts(t *testing.T) {
	f := newFixture(t)
	f.order(1, "2000", true)
	id := f.propose(1, "coolant", approved)
	master := f.store.data.approvals[id].Details.id("master_id")
	limit := f.store.data.limits[1].ConsentID
	for i, row := range []struct {
		master         int64
		amount, status string
	}{
		{master, "700", "succeeded"}, {master, "700", "pending"},
		{1, "150", "unknown"}, {1, "200", "pending"}, {2, "100", "reserved"},
		{3, "400", "canceled"}, {4, "300", "not_sent"},
	} {
		id := int64(i + 1)
		f.store.data.payments[id] = Payment{ID: id, OrderID: 1, MasterApprovalID: row.master, LimitConsentID: limit,
			Purpose: PurposeExtra, Amount: d(row.amount), Status: row.status}
	}
	f.balance(1, "1000")
	must(t, f.store.InTx(f.ctx, func(tx Tx) error {
		used, err := LimitUsed(f.ctx, tx, 1, master)
		if err == nil && !used.Equal(d("300")) {
			return fmt.Errorf("limit used outside current estimate = %s", used)
		}
		return err
	}))
}

func TestFractionalReceiptUnlimitedAndClosedOrder(t *testing.T) {
	f := newFixture(t)
	order := f.order(1, "unlimited", true)
	draft := f.propose(1, "voice", approved)
	f.balance(1, "unlimited")
	_, err := f.s.Complete(f.ctx, 1, draft, f.act(masterID, "done"))
	must(t, err)
	items := f.guard.charges[0].Receipt.Items
	if len(items) != 2 || items[0].Amount.Value != "4900.00" || items[1].Amount.Value != "3150.00" ||
		items[1].Quantity != 1 || items[1].Description != "Антифриз, 4,5 л" || items[1].Measure != "piece" {
		t.Fatalf("unexpected receipt: %+v", items)
	}
	order.Status = closed
	f.store.data.orders[1] = order
	f.balance(1, "0")
	_, err = f.s.Complete(f.ctx, 1, draft, f.act(masterID, "done"))
	wantError(t, err, "Заказ уже закрыт")
}

func TestProposalUnmatchedIdempotencyAndSupersession(t *testing.T) {
	f := newFixture(t)
	f.order(1, "1000", true)
	unmatched, err := f.s.Propose(f.ctx, 1, f.act(masterID, "unmatched"))
	must(t, err)
	if unmatched.DraftID != 0 || !reflect.DeepEqual(unmatched.Unmatched, []string{"missing", "unmatched"}) {
		t.Fatalf("unmatched proposal: %+v", unmatched)
	}
	action := f.act(masterID, "coolant")
	first, err := f.s.Propose(f.ctx, 1, action)
	must(t, err)
	replayed, err := f.s.Propose(f.ctx, 1, action)
	must(t, err)
	if replayed.DraftID != first.DraftID || replayed.Lines[0].ID == 0 {
		t.Fatalf("input replay created another draft: %+v", replayed)
	}
	better := f.propose(1, "half", approved)
	if state := f.store.data.lines[first.DraftID][0].Status; state != declined {
		t.Fatalf("old row state = %q", state)
	}
	_, err = f.s.Confirm(f.ctx, 1, first.DraftID, f.act(masterID, "confirm"))
	wantError(t, err, "заменена")
	_, err = f.s.Complete(f.ctx, 1, better, f.act(masterID, "done"))
	must(t, err)
	if !f.guard.charges[0].Amount.Equal(d("350")) {
		t.Fatal(f.guard.charges[0].Amount)
	}
}

func TestPartialRequiresTwoNewApprovalsAndQuestionIsAuditable(t *testing.T) {
	f := newFixture(t)
	f.order(1, "0", false)
	draft := f.propose(1, "partial", awaiting)
	pumpID := f.store.data.lines[draft][0].ID
	f.s.llm = responseLLM(fmt.Sprintf(`{"label":"partial","confidence":0.96,"selection":[{"line_id":%d,"quantity":1}]}`, pumpID))
	action := f.act(clientTG, "давайте, но без антифриза")
	outcome, err := f.s.Reply(f.ctx, OfferRef{1, draft, 1}, action, "", 100)
	must(t, err)
	if outcome != partialPreview {
		t.Fatal(outcome)
	}
	outcome, err = f.s.Reply(f.ctx, OfferRef{1, draft, 1}, action, "", 100)
	must(t, err)
	if outcome != repeated {
		t.Fatal(outcome)
	}
	var previewID int64
	for _, row := range f.store.data.approvals {
		if row.EventKey == action.EventKey {
			previewID = row.ID
		}
	}
	outcome, err = f.s.ConfirmSelection(f.ctx, 1, previewID, f.act(clientTG, "Подтвердить состав"))
	must(t, err)
	if outcome != partial {
		t.Fatal(outcome)
	}
	if got := f.store.data.approvals[previewID].Details.text("confirmed_at"); got != f.s.now().Format(time.RFC3339Nano) {
		t.Fatalf("confirmation timestamp = %q", got)
	}
	_, err = f.s.Reply(f.ctx, OfferRef{1, draft, 1}, f.act(clientTG, "да"), yes, 0)
	wantError(t, err, "обработан")
	var child Approval
	for _, a := range f.store.data.approvals {
		if a.Type == DraftType && a.Details.id("parent") == draft {
			child = a
		}
	}
	if child.ID == 0 || child.Actor != clientTG || !child.amount().Equal(d("4900")) || child.Details.text("state") != draftState {
		t.Fatalf("child draft = %+v", child)
	}
	must(t, f.s.SetLimit(f.ctx, 1, f.act(clientTG, "now unlimited"), LimitChange{Unlimited: true}))
	f.store.data.methods[1] = SavedMethod{ID: "saved"}
	f.s.llm = responseLLM(`{"reason":"leak"}`)
	state, err := f.s.Confirm(f.ctx, 1, child.ID, f.act(masterID, "updated estimate"))
	must(t, err)
	if state != awaiting {
		t.Fatalf("revised estimate bypassed fresh consent: %s", state)
	}
	f.s.llm = responseLLM(`{"label":"question","confidence":0.99,"selection":[]}`)
	ask := f.act(clientTG, "Что случилось с помпой?")
	outcome, err = f.s.Reply(f.ctx, OfferRef{1, child.ID, 1}, ask, "", 101)
	must(t, err)
	if outcome != question {
		t.Fatal(outcome)
	}
	var questionID int64
	for id, a := range f.store.data.approvals {
		if a.EventKey == ask.EventKey {
			questionID = id
		}
	}
	err = f.s.Answer(f.ctx, 1, questionID, f.act(clientTG, "not the master"))
	wantError(t, err, "Заказ не найден")
	must(t, f.s.Answer(f.ctx, 1, questionID, f.act(masterID, "Насос течёт через уплотнение.")))
	must(t, f.s.Answer(f.ctx, 1, questionID, f.act(masterID, "repeat")))
	if notice := f.store.data.notices[fmt.Sprintf("1:extra_work:answer:%d:0", questionID)]; notice.Recipient != clientTG || !strings.Contains(notice.Data.text("text"), "уплотнение") {
		t.Fatalf("wrong question answer: %+v", notice)
	}
	decline := f.act(clientTG, "Отказаться")
	outcome, err = f.s.Reply(f.ctx, OfferRef{1, child.ID, 1}, decline, no, 0)
	must(t, err)
	if outcome != no || f.store.data.lines[child.ID][0].Status != declined || len(f.guard.charges) != 0 {
		t.Fatalf("rejected child outcome = %q", outcome)
	}
}

func TestSimultaneousTextReplayAcrossOrders(t *testing.T) {
	f := newFixture(t)
	f.order(1, "0", true)
	f.order(2, "0", true)
	first, second := f.propose(1, "coolant", awaiting), f.propose(2, "coolant", awaiting)
	action := f.act(clientTG, "Да")
	_, err := f.s.Reply(f.ctx, OfferRef{1, first, 1}, action, "", 0)
	wantError(t, err, "Ответьте на сообщение")
	var calls atomic.Int32
	ready := make(chan struct{})
	f.s.llm = llmFake(func(ctx context.Context, _ string, _, _ json.RawMessage) (json.RawMessage, error) {
		if calls.Add(1) == 2 {
			close(ready)
		}
		select {
		case <-ready:
			return json.RawMessage(`{"label":"yes","confidence":0.99,"selection":[]}`), nil
		case <-ctx.Done():
			return nil, ctx.Err()
		}
	})
	ctx, cancel := context.WithTimeout(f.ctx, 5*time.Second)
	defer cancel()
	var wait sync.WaitGroup
	outcomes := make([]string, 2)
	for i, target := range []OfferRef{{1, first, 1}, {2, second, 1}} {
		wait.Go(func() {
			var err error
			outcomes[i], err = f.s.Reply(ctx, target, action, "", int64(100+i))
			if err != nil {
				t.Errorf("Reply: %v", err)
			}
		})
	}
	wait.Wait()
	if !reflect.DeepEqual(outcomes, []string{yes, repeated}) && !reflect.DeepEqual(outcomes, []string{repeated, yes}) {
		t.Fatalf("outcomes = %v", outcomes)
	}
	var replies int
	for _, a := range f.store.data.approvals {
		if a.Type == clientExtra {
			replies++
			if a.MessageID != action.MessageID || a.Details.id("offer_message_id") != 99+a.OrderID || a.Actor != clientTG {
				t.Fatalf("wrong Telegram evidence: %+v", a)
			}
		}
	}
	if replies != 1 {
		t.Fatalf("client reply records = %d", replies)
	}
}

func responseLLM(response string) LLM {
	return llmFake(func(_ context.Context, _ string, _, _ json.RawMessage) (json.RawMessage, error) {
		return json.RawMessage(response), nil
	})
}
