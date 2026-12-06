package extrawork

import (
	"context"
	"fmt"
	"io"
	"strconv"
	"strings"
	"testing"
)

type routerFake struct {
	commands  map[string]MessageHandler
	callbacks map[string]CallbackHandler
	messages  []MessageHandler
}

func newRouter() *routerFake {
	return &routerFake{commands: make(map[string]MessageHandler), callbacks: make(map[string]CallbackHandler)}
}

func (r *routerFake) Command(name string, h MessageHandler) { r.commands[name] = h }
func (r *routerFake) Callback(verbs []string, h CallbackHandler) {
	for _, verb := range verbs {
		r.callbacks[verb] = h
	}
}
func (r *routerFake) Message(h MessageHandler) { r.messages = append(r.messages, h) }

func (r *routerFake) message(ctx context.Context, msg Message, session *Session) (bool, error) {
	for _, handler := range r.messages {
		if handled, err := handler(ctx, msg, session); handled || err != nil {
			return handled, err
		}
	}
	return false, nil
}

type telegramMessage struct {
	chatID, id int64
	text       string
	markup     Markup
}

type telegramFake struct {
	messages []telegramMessage
	answers  []string
}

func (m *telegramFake) Send(_ context.Context, chatID int64, text string, markup Markup) (int64, error) {
	id := int64(len(m.messages) + 100)
	m.messages = append(m.messages, telegramMessage{chatID, id, text, markup})
	return id, nil
}

func (m *telegramFake) AnswerCallback(_ context.Context, callbackID string) error {
	m.answers = append(m.answers, callbackID)
	return nil
}

func (m *telegramFake) last() telegramMessage { return m.messages[len(m.messages)-1] }

func (r *routerFake) press(ctx context.Context, m telegramMessage, row, index int, session *Session) error {
	parts := strings.SplitN(m.markup.InlineKeyboard[row][index].CallbackData, ":", 4)
	order, _ := strconv.ParseInt(parts[2], 10, 64)
	cb := Callback{Actor: m.chatID, ChatID: m.chatID, MessageID: m.id, ID: fmt.Sprintf("%d-%d-%d", m.id, row, index), Verb: parts[1], OrderID: order, Arg: parts[3]}
	return r.callbacks[cb.Verb](ctx, cb, session)
}

func (f *fixture) deliver(telegram *telegramFake, key string) telegramMessage {
	f.t.Helper()
	row, exists := f.store.data.notices[key]
	if !exists {
		f.t.Fatalf("notification %q not queued", key)
	}
	text, markup, handled, err := RenderNotice(row)
	must(f.t, err)
	if !handled {
		f.t.Fatal(row)
	}
	id, err := telegram.Send(f.ctx, row.Recipient, text, markup)
	must(f.t, err)
	row.Data["message_id"] = id
	f.store.data.notices[key] = row
	return telegram.last()
}

func TestRouterTextToCheckout(t *testing.T) {
	f := newFixture(t)
	f.order(1, "0", false)
	router, telegram := newRouter(), &telegramFake{}
	Register(router, f.s, telegram, nil)
	var master, client Session
	handled, err := router.commands["extra"](f.ctx, Message{Actor: masterID, ChatID: masterID, CommandArgs: "1"}, &master)
	must(t, err)
	if !handled || master.State != findingState || !strings.Contains(telegram.last().text, "Опишите голосом") {
		t.Fatal(master, telegram.last())
	}
	handled, err = router.message(f.ctx, Message{Actor: masterID, ChatID: masterID, ID: 10, Text: "coolant"}, &master)
	must(t, err)
	if !handled || master.State != "" || !strings.Contains(telegram.last().text, "Итого 700 ₽") {
		t.Fatal(telegram.last())
	}
	proposal := telegram.last()
	var draftID int64
	for id, a := range f.store.data.approvals {
		if a.Type == DraftType {
			draftID = id
		}
	}
	must(t, router.press(f.ctx, proposal, 0, 0, &master))
	offer := f.deliver(telegram, fmt.Sprintf("1:extra_work:offer:%d.1:0", draftID))
	if offer.markup.InlineKeyboard[0][0].CallbackData != fmt.Sprintf("mk:x_yes:1:%d.1", draftID) ||
		!strings.HasPrefix(offer.text, "Заказ №1. Мастер сообщил:") || offer.chatID != clientTG {
		t.Fatal(offer)
	}
	for _, mt := range []struct {
		state   string
		replyTo int64
	}{{"", 0}, {"", 999}, {"ClaimInput:description", offer.id}} {
		client.State = mt.state
		handled, err := router.message(f.ctx, Message{Actor: clientTG, ChatID: clientTG, ID: 12, Text: "Да, давайте!", ReplyTo: mt.replyTo}, &client)
		must(t, err)
		if handled {
			t.Fatalf("extra router consumed unrelated message: %+v", mt)
		}
	}
	client.State = ""
	handled, err = router.message(f.ctx, Message{Actor: clientTG, ChatID: clientTG, ID: 13, Text: "Да, давайте!", ReplyTo: offer.id}, &client)
	must(t, err)
	if !handled || telegram.last().text != "Согласие сохранено." || len(f.guard.charges) != 0 {
		t.Fatal(telegram.last())
	}
	ready := f.deliver(telegram, fmt.Sprintf("1:extra_work:ready:%d:0", draftID))
	must(t, router.press(f.ctx, ready, 0, 0, &master))
	if len(f.guard.charges) != 1 || len(telegram.answers) != 2 || f.payments()[0].Mode != linkMode {
		t.Fatal(f.guard.charges, telegram.answers)
	}
}

func TestForceReplyOfferAndClarification(t *testing.T) {
	f := newFixture(t)
	f.order(1, "0", false)
	draft := f.propose(1, "coolant", awaiting)
	router, telegram := newRouter(), &telegramFake{}
	Register(router, f.s, telegram, nil)
	var client Session
	offer := f.deliver(telegram, fmt.Sprintf("1:extra_work:offer:%d.1:0", draft))
	must(t, router.press(f.ctx, offer, 2, 0, &client))
	prompt := telegram.last()
	if !prompt.markup.ForceReply || client.State != clientReplyState {
		t.Fatal(prompt, client)
	}
	_, err := router.message(f.ctx, Message{Actor: clientTG, ChatID: clientTG, ID: 14, Text: "Да", ReplyTo: 999}, &client)
	must(t, err)
	if !strings.Contains(telegram.last().text, "Ответьте на сообщение") || client.State != clientReplyState {
		t.Fatal(telegram.last(), client)
	}
	f.s.llm = responseLLM(`{"label":"no","confidence":0.99,"selection":[]}`)
	_, err = router.message(f.ctx, Message{Actor: clientTG, ChatID: clientTG, ID: 15, Text: "Ок.", ReplyTo: prompt.id}, &client)
	must(t, err)
	if client.State != "" || f.store.data.approvals[draft].Details.text("state") != awaiting {
		t.Fatal(client, f.store.data.approvals[draft])
	}
	for _, a := range f.store.data.approvals {
		if a.Type == clientExtra {
			if a.Details.text("classification") != unclear || a.Details.id("offer_message_id") != prompt.id {
				t.Fatal(a)
			}
			f.deliver(telegram, fmt.Sprintf("1:extra_work:clarify:%d:0", a.ID))
		}
	}
	if !strings.Contains(telegram.last().text, "Подтвердите или откажитесь.") {
		t.Fatal(telegram.last())
	}
}

func TestCustomLimitOrderAndVersionBinding(t *testing.T) {
	f := newFixture(t)
	f.order(1, "", true)
	f.order(2, "", true)
	router, telegram := newRouter(), &telegramFake{}
	bot := Register(router, f.s, telegram, nil)
	bot.RegisterLimits(router)
	var client Session
	must(t, bot.ShowLimit(f.ctx, clientTG, 1, clientTG, ""))
	first := telegram.last()
	must(t, router.press(f.ctx, first, 1, 0, &client))
	prompt1 := telegram.last()
	must(t, bot.ShowLimit(f.ctx, clientTG, 2, clientTG, ""))
	second := telegram.last()
	must(t, router.press(f.ctx, second, 1, 0, &client))
	prompt2 := telegram.last()
	must(t, router.press(f.ctx, second, 1, 0, &client))
	stalePrompt2 := telegram.last()
	_, err := router.message(f.ctx, Message{Actor: clientTG, ChatID: clientTG, ID: 16, Text: "2000"}, &client)
	wantError(t, err, "Ответьте на сообщение бота")
	if len(f.store.data.limits) != 0 {
		t.Fatal("unbound numeric answer set a limit")
	}
	_, err = router.message(f.ctx, Message{Actor: clientTG, ChatID: clientTG, ID: 17, Text: "2500,50", ReplyTo: prompt1.id}, &client)
	must(t, err)
	firstLimit := f.store.data.limits[1]
	if !firstLimit.Amount.Equal(d("2500.50")) || len(f.store.data.limits) != 1 || client.State != limitAmountState {
		t.Fatal(f.store.data.limits, client)
	}
	grant := f.store.data.approvals[firstLimit.ConsentID]
	if grant.Details.id("prompt_id") != prompt1.id || grant.Details["limit_version"] != int64(0) ||
		grant.RawText != "Разрешаю оплату выполненных допработ с сохранённой карты в пределах 2 500,50 ₽. Введено: 2500,50" {
		t.Fatal(grant)
	}
	_, err = router.message(f.ctx, Message{Actor: clientTG, ChatID: clientTG, ID: 18, Text: "1000", ReplyTo: prompt2.id}, &client)
	must(t, err)
	secondLimit := f.store.data.limits[2]
	_, err = router.message(f.ctx, Message{Actor: clientTG, ChatID: clientTG, ID: 19, Text: "5000", ReplyTo: stalePrompt2.id}, &client)
	must(t, err)
	if client.State != "" || !strings.Contains(telegram.last().text, "Настройки лимита уже изменились") || f.store.data.limits[2].ConsentID != secondLimit.ConsentID {
		t.Fatal(telegram.last(), f.store.data.limits)
	}
	must(t, router.press(f.ctx, first, 0, 2, &client))
	if f.store.data.limits[1].ConsentID != firstLimit.ConsentID {
		t.Fatal("stale preset overwrote a custom grant")
	}
	must(t, router.press(f.ctx, telegram.last(), 1, 1, &client))
	unlimited := telegram.last()
	if !strings.HasPrefix(unlimited.markup.InlineKeyboard[0][0].CallbackData, "mk:limitok:1:") || f.store.data.limits[1].Unlimited {
		t.Fatal("unlimited was granted before second confirmation")
	}
	must(t, router.press(f.ctx, unlimited, 0, 0, &client))
	f.balance(1, "unlimited")
}

type voiceFake struct{ downloads, transcriptions int }

func (f *voiceFake) Download(_ context.Context, fileID string) (io.ReadCloser, error) {
	f.downloads++
	return io.NopCloser(strings.NewReader(fileID)), nil
}
func (f *voiceFake) Transcribe(_ context.Context, ogg io.Reader) (string, error) {
	f.transcriptions++
	raw, err := io.ReadAll(ogg)
	return string(raw), err
}

func TestFindingVoiceSizeAndDuration(t *testing.T) {
	f := newFixture(t)
	f.order(1, "10000", true)
	router, telegram, voice := newRouter(), &telegramFake{}, &voiceFake{}
	Register(router, f.s, telegram, voice)
	session := Session{State: findingState, Data: Details{"order_id": 1}}
	message := Message{Actor: masterID, ChatID: masterID, ID: 99}
	for _, input := range []Voice{{ID: "voice", DurationSeconds: 241}, {ID: "voice", SizeBytes: 19_000_001}} {
		message.Voice = &input
		_, err := router.message(f.ctx, message, &session)
		wantError(t, err, "до 4 минут")
	}
	if voice.downloads != 0 || voice.transcriptions != 0 {
		t.Fatal(voice)
	}
	message.Voice = &Voice{ID: "voice", DurationSeconds: 240, SizeBytes: 19_000_000}
	_, err := router.message(f.ctx, message, &session)
	must(t, err)
	if voice.downloads != 1 || voice.transcriptions != 1 || !strings.Contains(telegram.last().text, "Итого 8 050 ₽") {
		t.Fatal(voice, telegram.last())
	}
}
