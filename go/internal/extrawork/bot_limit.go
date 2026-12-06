package extrawork

import (
	"context"
	"errors"
	"fmt"
	"regexp"
	"strconv"
	"strings"

	"github.com/shopspring/decimal"
)

const (
	limitInstructions = "Выберите общий лимит на выполненные допработы по этому заказу. " +
		"В пределах лимита сервис сможет списать оплату с сохранённой карты. " +
		"«Без лимита» разрешает допработы без верхней границы."
	staleLimitButtons = "Эти кнопки устарели. Выберите лимит заново."
	separateApproval  = "Допработы только после отдельного согласования."
)

// RegisterLimits mirrors the limit handlers in bot.client. Use this when the core
// delegates those handlers to this package. Register them with the core forms.
func (b *Bot) RegisterLimits(router Router) {
	router.Callback([]string{"lim", "limitok"}, b.changeLimit)
	router.Message(func(ctx context.Context, msg Message, session *Session) (bool, error) {
		if session.State != limitAmountState || msg.Text == "" || strings.HasPrefix(msg.Text, "/") {
			return false, nil
		}
		return true, b.customLimit(ctx, msg, session)
	})
}

// LimitKeyboard mirrors bot.keyboards.limit_keyboard for diagnostics and limit offers.
func LimitKeyboard(orderID, version int64) [][]Button {
	withVersion := func(text, value string) Button {
		return button(text, "lim", orderID, fmt.Sprintf("%d.%s", version, value))
	}
	return [][]Button{
		{withVersion("1 000 ₽", "1000"), withVersion("3 000 ₽", "3000"), withVersion("5 000 ₽", "5000")},
		{withVersion("Своя сумма", "custom"), withVersion("Без лимита", "unlimited")},
		{withVersion("Только с согласованием", "0")},
	}
}

// ShowLimit mirrors bot.client.show_limit for /start and consent to diagnostics checkout.
func (b *Bot) ShowLimit(ctx context.Context, chatID, orderID, actor int64, text string) error {
	version, err := b.service.LimitVersion(ctx, orderID, actor)
	if err != nil {
		return err
	}
	if text == "" {
		text = limitInstructions
	}
	_, err = b.messenger.Send(ctx, chatID, text, Markup{InlineKeyboard: LimitKeyboard(orderID, version)})
	return err
}

type limitBinding struct {
	OrderID, Version int64
}

func limitPrompts(session *Session) map[int64]limitBinding {
	prompts, _ := session.Data["limit_prompts"].(map[int64]limitBinding)
	if prompts == nil {
		prompts = make(map[int64]limitBinding)
	}
	return prompts
}

func (b *Bot) changeLimit(ctx context.Context, cb Callback, session *Session) error {
	if err := b.service.store.InTx(ctx, func(tx Tx) error {
		_, _, err := tx.ClientOrder(ctx, b.service.businessID, cb.OrderID, cb.Actor)
		return err
	}); err != nil {
		return err
	}
	if err := b.applyLimitCallback(ctx, cb, session); err != nil {
		return err
	}
	return b.messenger.AnswerCallback(ctx, cb.ID)
}

func (b *Bot) applyLimitCallback(ctx context.Context, cb Callback, session *Session) error {
	versionText, value, found := strings.Cut(cb.Arg, ".")
	version, err := strconv.ParseInt(versionText, 10, 64)
	if !found || !asciiDecimal.MatchString(versionText) || err != nil {
		return b.ShowLimit(ctx, cb.ChatID, cb.OrderID, cb.Actor, staleLimitButtons)
	}
	if cb.Verb == "lim" && (value == "custom" || value == "unlimited") {
		return b.askLimit(ctx, cb, session, value, versionText, version)
	}
	unlimited := cb.Verb == "limitok" && value == "unlimited"
	amount := decimal.Zero
	if !unlimited {
		if cb.Verb != "lim" || (value != "0" && value != "1000" && value != "3000" && value != "5000") {
			return FlowError("Выберите лимит с помощью кнопок.")
		}
		amount = decimal.RequireFromString(value)
	}
	text, reply := separateApproval, "Для допработ потребуется отдельное согласование."
	if unlimited {
		text = "Разрешаю оплату выполненных допработ с сохранённой карты без ограничения суммы."
		reply = "Согласие на допработы без ограничения суммы сохранено."
	} else if !amount.IsZero() {
		text = limitConsent(amount)
		reply = fmt.Sprintf("Лимит %s сохранён.", money(amount))
	}
	err = b.service.SetLimit(ctx, cb.OrderID, cb.action(text), LimitChange{Amount: amount, Unlimited: unlimited, ExpectedVersion: &version})
	var outdated LimitOutdated
	if errors.As(err, &outdated) {
		return b.ShowLimit(ctx, cb.ChatID, cb.OrderID, cb.Actor, outdated.Error())
	}
	if err != nil {
		return err
	}
	prompts := limitPrompts(session)
	for id, binding := range prompts {
		if binding.OrderID == cb.OrderID {
			delete(prompts, id)
		}
	}
	session.put("limit_prompts", prompts)
	if len(prompts) == 0 && session.State == limitAmountState {
		session.State = ""
	}
	return b.ShowLimit(ctx, cb.ChatID, cb.OrderID, cb.Actor, reply)
}

func (b *Bot) askLimit(ctx context.Context, cb Callback, session *Session, value, versionText string, version int64) error {
	current, err := b.service.LimitVersion(ctx, cb.OrderID, cb.Actor)
	if err != nil {
		return err
	}
	if current != version {
		return b.ShowLimit(ctx, cb.ChatID, cb.OrderID, cb.Actor, staleLimitButtons)
	}
	if value == "unlimited" {
		_, err := b.messenger.Send(ctx, cb.ChatID,
			"Разрешить списывать с сохранённой карты за выполненные допработы без ограничения суммы?",
			Markup{InlineKeyboard: [][]Button{{button("Да, без лимита", "limitok", cb.OrderID, versionText+".unlimited")}}})
		return err
	}
	prompt, err := b.messenger.Send(ctx, cb.ChatID,
		"Ответьте на это сообщение: введите лимит в рублях, например 2500 или 2500,50.", Markup{ForceReply: true})
	if err != nil {
		return err
	}
	prompts := limitPrompts(session)
	prompts[prompt] = limitBinding{cb.OrderID, version}
	session.put("limit_prompts", prompts)
	session.State = limitAmountState
	return nil
}

var customAmount = regexp.MustCompile(`^[0-9]{1,12}([.,][0-9]{1,2})?$`)

func limitConsent(amount decimal.Decimal) string {
	if amount.IsZero() {
		return separateApproval
	}
	return fmt.Sprintf("Разрешаю оплату выполненных допработ с сохранённой карты в пределах %s.", money(amount))
}

func (b *Bot) customLimit(ctx context.Context, msg Message, session *Session) error {
	prompts := limitPrompts(session)
	binding, ok := prompts[msg.ReplyTo]
	if !ok {
		return FlowError("Ответьте на сообщение бота с запросом суммы лимита для нужного заказа.")
	}
	value := strings.TrimFunc(msg.Text, pythonSpace)
	numeric := asciiDigits(value)
	if !customAmount.MatchString(numeric) {
		return FlowError("Введите сумму в рублях, например 2500 или 2500,50.")
	}
	amount := decimal.RequireFromString(strings.ReplaceAll(numeric, ",", "."))
	action := msg.action(limitConsent(amount) + " Введено: " + value)
	reply := fmt.Sprintf("Лимит %s сохранён.", money(amount))
	err := b.service.SetLimit(ctx, binding.OrderID, action, LimitChange{Amount: amount, ExpectedVersion: &binding.Version, PromptID: msg.ReplyTo})
	var outdated LimitOutdated
	if errors.As(err, &outdated) {
		reply = outdated.Error()
	} else if err != nil {
		return err
	}
	delete(prompts, msg.ReplyTo)
	session.put("limit_prompts", prompts)
	if len(prompts) == 0 {
		session.State = ""
	}
	return b.ShowLimit(ctx, msg.ChatID, binding.OrderID, msg.Actor, reply)
}
