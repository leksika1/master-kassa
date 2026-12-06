package extrawork

import (
	"context"
	"fmt"
	"github.com/leksika1/master-kassa/go/internal/llm"
	"regexp"
	"strconv"
	"strings"
)

const (
	findingState     = "ExtraInput:finding"
	answerState      = "ExtraInput:answer"
	clientReplyState = "ExtraInput:client_reply"
	limitAmountState = "LimitInput:amount"
)

// Session is the shared, per-chat FSM. The router serializes updates to a session.
// It should pass the same session to core and feature handlers in Python router order.
type Session struct {
	State string
	Data  Details
}

func (s *Session) put(key string, value any) {
	if s.Data == nil {
		s.Data = make(Details)
	}
	s.Data[key] = value
}

func (s *Session) clear() { s.State, s.Data = "", nil }

type Message struct {
	Actor, ChatID, ID, ReplyTo int64
	Text, CommandArgs          string
	Voice                      *Voice
	OfferButton                string
}

type Voice struct {
	ID              string
	DurationSeconds int
	SizeBytes       int64
}

type Callback struct {
	Actor, ChatID, MessageID, OrderID int64
	ID, Verb, Arg                     string
}

type MessageHandler func(context.Context, Message, *Session) (bool, error)
type CallbackHandler func(context.Context, Callback, *Session) error

type Bot struct {
	service   *Service
	messenger Messenger
	voice     VoiceInput
}

// Register mirrors bot.extra_work.register_extra_work. Run core forms before extra
// replies, and claims after extra replies.
func Register(router Router, service *Service, messenger Messenger, voice VoiceInput) *Bot {
	b := &Bot{service, messenger, voice}
	router.Command("extra", b.chooseOrder)
	router.Message(b.handleMessage)
	router.Callback([]string{"x_new", "x_confirm", "x_done", "x_retry", "x_reoffer", "x_yes", "x_no", "x_reply", "x_answer", "x_subset"}, b.extraCallback)
	return b
}

func (b *Bot) startFinding(ctx context.Context, chatID, orderID, actor int64, session *Session) error {
	err := b.service.store.InTx(ctx, func(tx Tx) error {
		order, err := tx.MasterOrder(ctx, b.service.businessID, orderID, actor)
		if err != nil {
			return err
		}
		return ensureInProgress(order)
	})
	if err != nil {
		return err
	}
	session.State, session.Data = findingState, Details{"order_id": orderID}
	return b.say(ctx, chatID, "Опишите голосом или текстом, что нашли и какие работы и детали нужны.")
}

var asciiDecimal = regexp.MustCompile(`^[0-9]+$`)

func (b *Bot) chooseOrder(ctx context.Context, msg Message, session *Session) (bool, error) {
	arg := asciiDigits(msg.CommandArgs)
	if len(arg) <= 10 && asciiDecimal.MatchString(arg) {
		orderID, _ := strconv.ParseInt(arg, 10, 64)
		return true, b.startFinding(ctx, msg.ChatID, orderID, msg.Actor, session)
	}
	orders, err := b.service.store.MasterOrders(ctx, b.service.businessID, msg.Actor)
	if err != nil {
		return true, err
	}
	var markup Markup
	for _, order := range orders {
		if order.Status == inProgress {
			markup.InlineKeyboard = append(markup.InlineKeyboard, []Button{button(fmt.Sprintf("Заказ №%d", order.ID), "x_new", order.ID, "")})
		}
	}
	if len(markup.InlineKeyboard) == 0 {
		return true, b.say(ctx, msg.ChatID, "У вас нет заказов на этапе ремонта.")
	}
	_, err = b.messenger.Send(ctx, msg.ChatID, "Выберите заказ для допработ.", markup)
	return true, err
}

func (msg Message) action(text string) Action {
	return Action{msg.Actor, msg.ID, fmt.Sprintf("msg:%d", msg.ID), text}
}

func (cb Callback) action(text string) Action {
	return Action{cb.Actor, cb.MessageID, "cb:" + cb.ID, text}
}

func (b *Bot) say(ctx context.Context, chatID int64, text string) error {
	_, err := b.messenger.Send(ctx, chatID, text, Markup{})
	return err
}

func (b *Bot) showProposal(ctx context.Context, msg Message, session *Session, text string) error {
	if err := llm.Admit(ctx); err != nil {
		return err
	}
	orderID := session.Data.id("order_id")
	proposal, err := b.service.Propose(ctx, orderID, msg.action(text))
	if err != nil {
		return err
	}
	if proposal.DraftID == 0 {
		prompt := "Уточните работы и количества и пришлите полный список ещё раз."
		if len(proposal.Unmatched) > 0 {
			prompt += "\n" + strings.Join(proposal.Unmatched, "\n")
		}
		return b.sendLong(ctx, msg.ChatID, prompt, Markup{})
	}
	session.clear()
	text = fmt.Sprintf("Допработы по заказу №%d\n%s\nИтого %s", orderID, itemsText(proposal.Lines), money(total(proposal.Lines)))
	return b.sendLong(ctx, msg.ChatID, text, Markup{InlineKeyboard: [][]Button{
		{button("Подтвердить смету", "x_confirm", orderID, fmt.Sprint(proposal.DraftID))},
		{button("Описать заново", "x_new", orderID, "")},
	}})
}

var newline = regexp.MustCompile(`\r\n|[\r\n\x0b\x0c\x1c-\x1e\x{85}\x{2028}\x{2029}]`)

func (b *Bot) sendLong(ctx context.Context, chatID int64, text string, markup Markup) error {
	const limit = 3700
	lines := newline.Split(text, -1)
	if len(lines) > 0 && lines[len(lines)-1] == "" {
		lines = lines[:len(lines)-1]
	}
	var current []rune
	for _, line := range lines {
		row := []rune(line)
		for len(row) > limit {
			if len(current) > 0 {
				if err := b.say(ctx, chatID, string(current)); err != nil {
					return err
				}
				current = nil
			}
			if err := b.say(ctx, chatID, string(row[:limit])); err != nil {
				return err
			}
			row = row[limit:]
		}
		if len(current)+len(row)+1 > limit {
			if err := b.say(ctx, chatID, string(current)); err != nil {
				return err
			}
			current = nil
		}
		if len(current) > 0 {
			current = append(current, '\n')
		}
		current = append(current, row...)
	}
	if len(current) == 0 {
		return nil
	}
	_, err := b.messenger.Send(ctx, chatID, string(current), markup)
	return err
}

func (b *Bot) findingVoice(ctx context.Context, msg Message, session *Session) error {
	if msg.Voice.DurationSeconds > 240 || msg.Voice.SizeBytes > 19_000_000 {
		return FlowError("Пришлите запись до 4 минут или опишите работы текстом.")
	}
	if b.voice == nil {
		return fmt.Errorf("extra-work voice input is not configured")
	}
	if err := b.service.store.InTx(ctx, func(tx Tx) error {
		_, err := tx.MasterOrder(ctx, b.service.businessID, session.Data.id("order_id"), msg.Actor)
		return err
	}); err != nil {
		return err
	}
	audio, err := b.voice.Download(ctx, msg.Voice.ID)
	if err != nil {
		return err
	}
	defer audio.Close()
	transcript, err := b.voice.Transcribe(ctx, audio)
	if err != nil {
		return err
	}
	return b.showProposal(ctx, msg, session, transcript)
}

type replyBinding struct {
	OfferRef
	MessageID int64
}

func finishClientReply(session *Session) {
	if session.State == clientReplyState {
		session.State = ""
	}
	session.put("extra_reply", nil)
}

var replies = map[string]string{
	yes:       "Согласие сохранено.",
	no:        "Отказ сохранён. Мастер получит уведомление.",
	partial:   "Передали мастеру новый состав работ. Попросим подтвердить обновлённую смету.",
	question:  "Вопрос отправлен мастеру.",
	repeated:  "Ваш ответ уже обработан.",
	reoffered: "Сохранённая карта изменилась. Отправим новый запрос на оплату по ссылке.",
}

func (b *Bot) handleMessage(ctx context.Context, msg Message, session *Session) (bool, error) {
	if msg.Voice != nil && session.State == findingState {
		return true, b.findingVoice(ctx, msg, session)
	}
	if msg.Text == "" || strings.HasPrefix(msg.Text, "/") {
		return false, nil
	}
	switch session.State {
	case findingState:
		return true, b.showProposal(ctx, msg, session, msg.Text)
	case answerState:
		if msg.ReplyTo == 0 || msg.ReplyTo != session.Data.id("prompt_id") {
			return true, b.say(ctx, msg.ChatID, "Ответьте на сообщение бота с просьбой написать ответ клиенту.")
		}
		if err := b.service.Answer(ctx, session.Data.id("order_id"), session.Data.id("question_id"), msg.action(msg.Text)); err != nil {
			return true, err
		}
		session.clear()
		return true, b.say(ctx, msg.ChatID, "Ответ отправлен клиенту.")
	case "", clientReplyState:
		return b.handleReplyMessage(ctx, msg, session)
	default:
		return false, nil
	}
}

func (b *Bot) handleReplyMessage(ctx context.Context, msg Message, session *Session) (bool, error) {
	if msg.ReplyTo != 0 {
		var target *OfferRef
		explicit, bound := session.Data["extra_reply"].(replyBinding)
		if bound && explicit.MessageID == msg.ReplyTo {
			target = &explicit.OfferRef
		} else {
			var err error
			target, err = b.service.FindReply(ctx, msg.Actor, msg.ReplyTo)
			if err == nil && target == nil && msg.OfferButton != "" {
				target, err = b.service.FindUncertainReply(ctx, msg.Actor, msg.OfferButton)
			}
			if err != nil {
				return true, err
			}
		}
		if target != nil {
			result, err := b.service.Reply(ctx, *target, msg.action(msg.Text), "", msg.ReplyTo)
			if err != nil {
				return true, err
			}
			finishClientReply(session)
			if text := replies[result]; text != "" {
				return true, b.say(ctx, msg.ChatID, text)
			}
			return true, nil
		}
	}
	if session.State == clientReplyState {
		return true, b.say(ctx, msg.ChatID, "Ответьте на сообщение с актуальной сметой допработ.")
	}
	if msg.ReplyTo != 0 {
		awaiting, err := b.service.store.HasAwaitingOffer(ctx, b.service.businessID, msg.Actor)
		if err != nil {
			return true, err
		}
		if awaiting {
			return true, b.say(ctx, msg.ChatID, "Ответьте на актуальную смету допработ или нажмите в ней кнопку «Написать ответ».")
		}
	}
	return false, nil
}

func (b *Bot) extraCallback(ctx context.Context, cb Callback, session *Session) error {
	if cb.Verb == "x_new" {
		if err := b.startFinding(ctx, cb.ChatID, cb.OrderID, cb.Actor, session); err != nil {
			return err
		}
		return b.messenger.AnswerCallback(ctx, cb.ID)
	}
	switch cb.Verb {
	case "x_yes", "x_no", "x_reply":
		return b.clientCallback(ctx, cb, session)
	case "x_reoffer":
		target, err := parseOffer(cb.OrderID, cb.Arg)
		if err != nil {
			return err
		}
		if err := b.service.ReofferPayment(ctx, target, cb.action("Запросить оплату выполненных допработ снова")); err != nil {
			return err
		}
		if err := b.messenger.AnswerCallback(ctx, cb.ID); err != nil {
			return err
		}
		return b.say(ctx, cb.ChatID, "Запрос отправлен клиенту.")
	}
	target, err := strconv.ParseInt(cb.Arg, 10, 64)
	if err != nil {
		return err
	}
	var prompt string
	switch cb.Verb {
	case "x_confirm":
		var result string
		result, err = b.service.Confirm(ctx, cb.OrderID, target, cb.action("Подтвердить смету допработ"))
		prompt = "Смета уже обработана."
		if result == approved {
			prompt = "Допработы согласованы. Можно приступать."
		} else if result == awaiting {
			prompt = "Запрос на согласование отправлен клиенту."
		}
	case "x_done":
		var result *PaymentResult
		result, err = b.service.Complete(ctx, cb.OrderID, target, cb.action("Допработы выполнены"))
		prompt = "Допработы отмечены выполненными. Запросили согласие на оплату по ссылке."
		if result != nil {
			prompt = "Допработы отмечены выполненными. Проверяем результат оплаты."
		}
	case "x_retry":
		_, err = b.service.RetryLink(ctx, cb.OrderID, target, cb.action("Получить новую ссылку на оплату допработ"))
		prompt = "Запрос новой ссылки принят."
	case "x_subset":
		var outcome string
		outcome, err = b.service.ConfirmSelection(ctx, cb.OrderID, target, cb.action("Подтвердить состав"))
		prompt = replies[outcome]
	case "x_answer":
		err = b.service.CheckQuestion(ctx, cb.OrderID, target, cb.Actor)
		if err == nil {
			sent, sendErr := b.messenger.Send(ctx, cb.ChatID, "Напишите ответ клиенту в ответ на это сообщение.", Markup{ForceReply: true})
			if sendErr != nil {
				return sendErr
			}
			session.State, session.Data = answerState, Details{"order_id": cb.OrderID, "question_id": target, "prompt_id": sent}
			return b.messenger.AnswerCallback(ctx, cb.ID)
		}
	}
	if err != nil {
		return err
	}
	if err := b.messenger.AnswerCallback(ctx, cb.ID); err != nil {
		return err
	}
	return b.say(ctx, cb.ChatID, prompt)
}

func (b *Bot) clientCallback(ctx context.Context, cb Callback, session *Session) error {
	target, err := parseOffer(cb.OrderID, cb.Arg)
	if err != nil {
		return err
	}
	if cb.Verb == "x_reply" {
		if err := b.service.CheckReply(ctx, target, cb.Actor); err != nil {
			return err
		}
		id, err := b.messenger.Send(ctx, cb.ChatID,
			"Напишите, согласны ли вы с этой сметой или какие позиции изменить. Можно задать вопрос мастеру.", Markup{ForceReply: true})
		if err != nil {
			return err
		}
		session.State = clientReplyState
		session.put("extra_reply", replyBinding{target, id})
	} else {
		answer, text := no, "Отказаться"
		if cb.Verb == "x_yes" {
			answer, text = yes, "Согласен"
		}
		outcome, err := b.service.Reply(ctx, target, cb.action(text), answer, 0)
		if err != nil {
			return err
		}
		if binding, ok := session.Data["extra_reply"].(replyBinding); ok && binding.OfferRef == target {
			finishClientReply(session)
		}
		if err := b.say(ctx, cb.ChatID, replies[outcome]); err != nil {
			return err
		}
	}
	return b.messenger.AnswerCallback(ctx, cb.ID)
}
