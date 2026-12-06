package claims

import (
	"context"
	"encoding/json"
	"fmt"
	"slices"
	"strings"
	"testing"
	"unicode/utf16"
)

type testRouter struct {
	commands map[string]func(context.Context, Message, string, Session) error
	text     func(context.Context, Message, Session) (bool, error)
	callback func(context.Context, Callback, Session) (bool, error)
}

func (r *testRouter) OnCommand(name string, h func(context.Context, Message, string, Session) error) {
	if r.commands == nil {
		r.commands = make(map[string]func(context.Context, Message, string, Session) error)
	}
	r.commands[name] = h
}
func (r *testRouter) OnText(h func(context.Context, Message, Session) (bool, error)) { r.text = h }
func (r *testRouter) OnCallback(prefix string, h func(context.Context, Callback, Session) (bool, error)) {
	if prefix != "claim" {
		panic("unexpected claim router prefix")
	}
	r.callback = h
}

type testSession struct {
	state string
	data  Fields
}

func (s *testSession) State() string         { return s.state }
func (s *testSession) SetState(state string) { s.state = state }
func (s *testSession) Get(key string, value any) bool {
	return json.Unmarshal(s.data[key], value) == nil && !isNull(s.data[key])
}
func (s *testSession) Set(key string, value any) {
	if s.data == nil {
		s.data = Fields{}
	}
	s.data[key] = raw(value)
}

type sentMessage struct {
	chatID int64
	RenderedMessage
}

type testMessenger struct {
	sent    []sentMessage
	edits   []Keyboard
	answers []string
}

func (m *testMessenger) Send(_ context.Context, chatID int64, text string, keyboard Keyboard) error {
	m.sent = append(m.sent, sentMessage{chatID, RenderedMessage{text, keyboard}})
	return nil
}
func (m *testMessenger) EditKeyboard(_ context.Context, _, _ int64, keyboard Keyboard) error {
	m.edits = append(m.edits, keyboard)
	return nil
}
func (m *testMessenger) AnswerCallback(_ context.Context, callbackID string) error {
	m.answers = append(m.answers, callbackID)
	return nil
}

func TestRegisteredBotHandlesClientTextAndOwnerCallback(t *testing.T) {
	f := setup(t)
	router, messenger, session := &testRouter{}, &testMessenger{}, &testSession{}
	RegisterBot(router, f.Service, messenger, func(_ context.Context, msg Message, _ Session) (bool, error) {
		return msg.ReplyToMessageID == 18, nil
	}, nil)
	for _, msg := range []Message{
		{ChatID: clientID, Actor: clientID, ID: 19, Text: "Да, согласен", ReplyToMessageID: 18},
		{ChatID: ownerID, Actor: ownerID, ID: 20, Text: "Покажи возвраты"},
		{ChatID: 101, Actor: 101, ID: 21, Text: "Стук"},
	} {
		if handled, err := router.text(t.Context(), msg, session); err != nil || handled {
			t.Fatalf("intercepted another route: %v, %v", handled, err)
		}
	}
	session.SetState("other:dialog")
	msg := Message{ChatID: clientID, Actor: clientID, ID: 22, Text: "Стучит после ремонта"}
	if handled, err := router.text(t.Context(), msg, session); err != nil || handled {
		t.Fatalf("intercepted active dialog: %v, %v", handled, err)
	}
	session.SetState("")
	handled, err := router.text(t.Context(), msg, session)
	if err != nil || !handled || len(messenger.sent) != 1 ||
		messenger.sent[0].Text != "Претензия №1 по заказу №10 передана на рассмотрение." {
		t.Fatalf("client text did not open claim: %+v, %v", messenger.sent, err)
	}
	parts, _ := RenderNotification(f.card(1, 1))
	cb := Callback{ID: "owner-click", Data: parts[0].Keyboard[0][0].CallbackData, Actor: ownerID, Message: Message{ID: 30, ChatID: ownerID}}
	handled, err = router.callback(t.Context(), cb, session)
	if err != nil || !handled || f.rules.sends.Load() != 1 || len(messenger.edits) != 1 || messenger.edits[0] != nil ||
		messenger.sent[1].Text != "Решение принято." || !slices.Equal(messenger.answers, []string{"owner-click"}) {
		t.Fatalf("owner callback failed: %+v, %v", messenger, err)
	}
}

func TestClientTextRequiresConfirmationUnlessComplaintIsClear(t *testing.T) {
	for text, expected := range map[string]bool{
		"Спасибо!": false, "После ремонта больше не стучит": false, "После ремонта снова стучит": true,
		"Появилась течь": true, "Верните деньги": true, "неработает": false,
	} {
		if complaintIntent(text) != expected {
			t.Errorf("unexpected intent for %q", text)
		}
	}
	f := setup(t)
	router, messenger, session := &testRouter{}, &testMessenger{}, &testSession{}
	awaiting := true
	RegisterBot(router, f.Service, messenger, nil, func(context.Context, int64) (bool, error) { return awaiting, nil })
	msg := Message{ChatID: clientID, Actor: clientID, ID: 22, Text: "Есть проблема"}
	handled, err := router.text(t.Context(), msg, session)
	if err != nil || !handled || !strings.Contains(messenger.sent[0].Text, "актуальную смету") || len(f.db.approvals) != 0 {
		t.Fatalf("awaiting estimate routing: %+v, %v", messenger.sent, err)
	}
	awaiting = false
	handled, err = router.text(t.Context(), msg, session)
	if err != nil || !handled || len(messenger.sent) != 2 || len(messenger.sent[1].Keyboard) != 1 || len(f.db.approvals) != 0 {
		t.Fatalf("ambiguous intake: %+v, %v", messenger.sent, err)
	}
	cb := Callback{ID: "confirm", Actor: clientID, Data: messenger.sent[1].Keyboard[0][0].CallbackData, Message: Message{ID: 50, ChatID: clientID}}
	for range 2 {
		if handled, err := router.callback(t.Context(), cb, session); err != nil || !handled {
			t.Fatalf("confirmation: %t, %v", handled, err)
		}
	}
	claim := f.db.approvals[1]
	if len(f.db.approvals) != 1 || claim.MessageID != msg.ID || claim.Text != msg.Text || claim.Actor != clientID {
		t.Fatalf("confirmation lost the original message or duplicated the claim: %+v", f.db.approvals)
	}
}

func TestRedoVisitIsRestrictedToTheClientAndAssignedMaster(t *testing.T) {
	f := setup(t)
	ctx := t.Context()
	order := f.db.orders[orderID]
	order.MasterTelegramID = 101
	f.db.orders[orderID] = order
	id := f.submit(t, 20)
	claim := f.db.approvals[id]
	claim.Details = withFields(claim.Details, map[string]any{"decision": redo})
	f.db.approvals[id] = claim
	if err := f.RequestVisit(ctx, id, clientID); err == nil {
		t.Fatal("client requested a visit before the owner approved it")
	}
	if _, err := f.Approve(ctx, id, 1, ownerAction(21), false, nil); err != nil {
		t.Fatal(err)
	}
	if len(f.notices("claim_redo_master")) != 1 || f.rules.sends.Load() != 0 {
		t.Fatal("redo did not notify the master or sent a refund")
	}
	if err := f.RequestVisit(ctx, id, ownerID); err == nil {
		t.Fatal("a different Telegram user requested a visit")
	}
	if err := f.SuggestVisit(ctx, id, ownerID, nil); err == nil {
		t.Fatal("a different Telegram user opened the scheduling dialogue")
	}
	action := HumanAction{Actor: 101, MessageID: 25, EventKey: "msg:25", Text: " Завтра в 15:30 "}
	for range 2 {
		if err := f.RequestVisit(ctx, id, clientID); err != nil {
			t.Fatal(err)
		}
		if err := f.SuggestVisit(ctx, id, 101, &action); err != nil {
			t.Fatal(err)
		}
	}
	requests, suggestions := f.notices("claim_visit_request"), f.notices("claim_visit_time")
	if len(requests) != 1 || requests[0].Recipient != 101 || len(suggestions) != 1 || suggestions[0].Recipient != clientID ||
		field[string](suggestions[0].Data, "time") != "Завтра в 15:30" {
		t.Fatalf("visit notices were misrouted, duplicated or lost the time: %+v, %+v", requests, suggestions)
	}
}

func TestClaimCommandOrderPaginationAndStaleIntake(t *testing.T) {
	f := setup(t)
	for id := int64(11); id <= 19; id++ {
		order := f.db.orders[orderID]
		order.ID = id
		f.db.orders[id] = order
		f.db.assets[id] = strings.Repeat("🚙", 60)
	}
	router, messenger, session := &testRouter{}, &testMessenger{}, &testSession{}
	RegisterBot(router, f.Service, messenger, nil, nil)
	msg := Message{ChatID: clientID, Actor: clientID, ID: 21, Text: "/claim"}
	if err := router.commands["claim"](t.Context(), msg, "", session); err != nil || session.State() != complaintState {
		t.Fatalf("claim command did not enter intake: %v", err)
	}
	msg.ID, msg.Text = 22, "Снова стучит"
	handled, err := router.text(t.Context(), msg, session)
	if err != nil || !handled || session.State() != orderState || len(messenger.sent[1].Keyboard) != 9 {
		t.Fatalf("order page was not opened: %+v, %v", messenger, err)
	}
	firstPage := messenger.sent[1].Keyboard
	if firstPage[0][0].Text != "№19 · "+strings.Repeat("🚙", 42) || firstPage[8][0].CallbackData != "claim:orders:22:0:1" {
		t.Fatalf("unexpected order list: %+v", firstPage)
	}
	cb := Callback{
		ID: "click", Actor: clientID, Data: firstPage[8][0].CallbackData,
		Message: Message{ID: 23, ChatID: msg.ChatID},
	}
	if _, err := router.callback(t.Context(), cb, session); err != nil {
		t.Fatal(err)
	}
	secondPage := messenger.edits[0]
	if len(secondPage) != 3 || secondPage[1][0].CallbackData != "claim:order:22:0:10" {
		t.Fatalf("unexpected page: %+v", secondPage)
	}
	cb.Data = secondPage[1][0].CallbackData
	if _, err := router.callback(t.Context(), cb, session); err != nil || session.State() != "" {
		t.Fatalf("order selection did not submit: %v", err)
	}
	if _, err := router.callback(t.Context(), cb, &testSession{}); err != nil {
		t.Fatalf("saved claim was not acknowledged after losing the session: %v", err)
	}
	if len(f.db.approvals) != 1 || !strings.Contains(messenger.sent[len(messenger.sent)-1].Text, "Претензия №1") {
		t.Fatalf("replay did not acknowledge the existing claim: %+v", messenger.sent)
	}
	claim := f.db.approvals[1]
	if claim.MessageID != 22 || claim.EventKey != "msg:22" || claim.Text != msg.Text || claim.OrderID != orderID {
		t.Fatalf("claim evidence was not the original message: %+v", claim)
	}
}

func TestBotRefundEditorAndExternalReconciliationCommand(t *testing.T) {
	f := setup(t)
	id := f.submit(t, 20)
	router, messenger, session := &testRouter{}, &testMessenger{}, &testSession{}
	RegisterBot(router, f.Service, messenger, nil, nil)
	cb := Callback{ID: "edit", Actor: ownerID, Message: Message{ID: 30, ChatID: ownerID}}
	click := func(verb string, value int) {
		t.Helper()
		cb.Data = fmt.Sprintf("claim:%s:%d:1:%d", verb, id, value)
		if handled, err := router.callback(t.Context(), cb, session); err != nil || !handled {
			t.Fatalf("%s failed: %v", verb, err)
		}
	}
	click("edit", 0)
	if label := messenger.sent[0].Keyboard[0][0].Text; label != "✓ 1. Масло, 4,5 л · 5 175 ₽" {
		t.Fatalf("wrong selected item label: %s", label)
	}
	click("toggle", 0)
	click("toggle", 1)
	click("save", 0)
	if f.card(id, 2).Kind != "claim_proposal" || messenger.edits[2] != nil {
		t.Fatal("editor did not publish and close")
	}
	calls := 0
	f.rules.reconcile = func(business, payment int64, id string, indexes []int, action HumanAction) error {
		calls++
		if business != tenant || payment != paymentID || id != "external-id" || !slices.Equal(indexes, []int{0, 1}) ||
			action.EventKey != "45" || action.Actor != ownerID || action.Text != "/reconcile_refund 30 external-id 1,2" {
			t.Fatalf("unexpected guard reconciliation request: %d %d %s %v %+v", business, payment, id, indexes, action)
		}
		return nil
	}
	cmd := router.commands["reconcile_refund"]
	msg := Message{ChatID: clientID, Actor: clientID, ID: 45, Text: "/reconcile_refund 30 external-id 1,2"}
	if err := cmd(t.Context(), msg, "30 external-id 1,2", session); err == nil {
		t.Fatal("client could reconcile")
	}
	msg.Actor, msg.ChatID = ownerID, ownerID
	if err := cmd(t.Context(), msg, "30 external-id 1,٢", session); err == nil {
		t.Fatal("non-ASCII line index was accepted")
	}
	if err := cmd(t.Context(), msg, "30 external-id 1,2", session); err != nil || calls != 1 {
		t.Fatalf("manual reconcile handler failed: %v, %d", err, calls)
	}
}

func TestLongProposalSplitsWithButtonsOnFinalMessage(t *testing.T) {
	f := setup(t)
	id := f.submit(t, 20)
	notice := f.card(id, 1)
	coverage := field[map[string]lineWarranty](notice.Data, "line_warranties")["0"]
	warranties := make(map[string]lineWarranty)
	var indexes []int
	for index := range 8 {
		line := coverage
		line.Description = fmt.Sprintf("%d.", index) + strings.Repeat("Д", 126)
		warranties[fmt.Sprint(index)] = line
		indexes = append(indexes, index)
	}
	rule := *field[*namedWarranty](notice.Data, "warranty")
	rule.Conditions = strings.Repeat("В", 2000)
	notice.Data = withFields(notice.Data, map[string]any{
		"complaint": strings.Repeat("🚗", 700), "owner_text": strings.Repeat("Б", 500),
		"line_indexes": indexes, "line_warranties": warranties, "warranty_rules": map[string]namedWarranty{"parts": rule},
	})
	parts, ok := RenderNotification(notice)
	if !ok || len(parts) < 2 || parts[len(parts)-1].Keyboard[0][0].Text != "Возврат по №30" {
		t.Fatalf("large card did not split: %d messages", len(parts))
	}
	lastLine := false
	for i, part := range parts {
		if len(utf16.Encode([]rune(part.Text))) > 4096 || (i < len(parts)-1 && part.Keyboard != nil) {
			t.Fatalf("invalid part %d", i)
		}
		lastLine = lastLine || strings.Contains(part.Text, "7.")
	}
	if !lastLine {
		t.Fatal("last receipt line was lost")
	}
}
