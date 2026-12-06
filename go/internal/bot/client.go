package bot

import (
	"context"
	"errors"
	"fmt"
	"regexp"
	"slices"
	"strconv"
	"strings"

	"github.com/leksika1/master-kassa/go/internal/domain"
	"github.com/leksika1/master-kassa/go/internal/rules"
	"github.com/leksika1/master-kassa/go/internal/services"
	"github.com/shopspring/decimal"
)

func (r *Runtime) start(ctx context.Context, m *Message, token string) error {
	r.setDialog(m.Chat.ID, nil)
	if r.features != nil {
		r.features.reset(m.Chat.ID)
	}
	if token == "" {
		return r.help(ctx, m)
	}
	bound, amount, err := r.Orders.Bind(ctx, token, m.From.ID)
	if err != nil {
		return err
	}
	order, view, err := r.Billing.ClientCheckoutView(ctx, bound.ID, m.From.ID)
	if err != nil {
		return err
	}
	switch {
	case view.Kind == "diagnostics_offer" && view.Data["welcome"] == true:
		return r.say(ctx, m.Chat.ID, r.Orders.Catalog.Messages.Welcome+"\n\n"+fmt.Sprintf(startConsent, money(amount)), one(acceptCheckout, "join", order.ID, ""))
	case view.Kind == "diagnostics_waiting":
		return r.showLimit(ctx, m.Chat.ID, m.From.ID, order.ID, "Ссылку пришлём, когда диагностика будет готова.")
	case view.Kind != "":
		text, markup, err := render(notification{Order: order.ID, Kind: view.Kind, Data: view.Data}, r.Fake != nil)
		if err != nil {
			return err
		}
		return r.say(ctx, m.Chat.ID, text, markup)
	}
	if err = r.say(ctx, m.Chat.ID, fmt.Sprintf("Заказ №%d привязан к вашему Telegram.", order.ID), nil); err != nil {
		return err
	}
	switch order.Status {
	case domain.DiagnosticsPaid, domain.EstimateConfirmed, domain.InProgress:
		return r.showLimit(ctx, m.Chat.ID, m.From.ID, order.ID, limitInstructions)
	}
	return nil
}

func (r *Runtime) help(ctx context.Context, m *Message) error {
	business, err := r.Orders.Business(ctx)
	if err != nil {
		return err
	}
	client, err := r.Orders.HasClientOrder(ctx, m.From.ID)
	if err != nil {
		return err
	}
	return r.say(ctx, m.Chat.ID, helpText(slices.Contains(business.Masters, m.From.ID), slices.Contains(business.Owners, m.From.ID), client), nil)
}

func helpText(master, owner, client bool) string {
	var actions []string
	if master {
		actions = append(actions, "/new — принять заказ\n/orders — активные заказы\n/extra — предложить допработы")
	}
	if owner {
		actions = append(actions, "/owner — кабинет владельца\n"+ownerActions)
	}
	if client {
		actions = append(actions, "/claim — сообщить о проблеме с заказом\nСсылка или QR от мастера открывают заказ.")
	}
	if len(actions) == 0 {
		return "Откройте ссылку или отсканируйте QR, который выдал мастер."
	}
	return strings.Join(actions, "\n\n")
}
func (r *Runtime) showLimit(ctx context.Context, chat, actor int64, order int, text string) error {
	version, err := r.Billing.LimitVersion(ctx, order, actor)
	if err != nil {
		return err
	}
	return r.say(ctx, chat, text, limitKeyboard(order, version))
}
func (r *Runtime) clientAction(ctx context.Context, cb *Callback, verb string, order int, arg string) error {
	chat, actor := cb.Message.Chat.ID, cb.From.ID
	if err := r.Orders.CheckClient(ctx, order, actor); err != nil {
		return err
	}
	switch verb {
	case "join":
		if _, err := r.Billing.AcceptCheckout(ctx, order, callbackAction(cb, acceptCheckout)); err != nil {
			return err
		}
		return r.showLimit(ctx, chat, actor, order, limitInstructions)
	case "lim", "limitok":
		return r.changeLimit(ctx, cb, verb, order, arg)
	case "fake":
		if r.Fake == nil {
			return services.FlowError("Эта кнопка доступна в режиме демонстрации.")
		}
		operation, err := strconv.Atoi(arg)
		if err != nil {
			return err
		}
		if err = r.Billing.FakePay(ctx, order, actor, operation, r.Fake); err != nil {
			return err
		}
		return r.say(ctx, chat, "Тестовая оплата выполнена. Проверяем чек.", nil)
	}
	purpose := domain.Final
	if verb == "retrylink" {
		purpose = domain.Diagnostics
	}
	mode := map[string]string{"card": "card", "invoice": "invoice", "retrycard": "card", "retryinv": "invoice", "retrylink": "link"}[verb]
	var retry *int
	card := arg
	if strings.HasPrefix(verb, "retry") {
		retryID, cardKey, _ := strings.Cut(arg, ".")
		card = cardKey
		if retryID != "" {
			id, err := strconv.Atoi(retryID)
			if err != nil {
				return err
			}
			retry = &id
		}
	}
	text := map[string]string{"card": "Подтверждаю списание сохранённым способом оплаты", "invoice": "Прошу прислать итоговый счёт", "link": "Прошу новую ссылку для оплаты диагностики"}[mode]
	if _, err := r.Billing.ChooseCheckout(ctx, order, callbackAction(cb, text), purpose, mode, card, retry); err != nil {
		return err
	}
	return r.say(ctx, chat, "Запрос принят.", nil)
}

var digits = regexp.MustCompile(`^[0-9]+$`)
var limitMoney = regexp.MustCompile(`^\p{Nd}{1,12}([.,]\p{Nd}{1,2})?$`)

func (r *Runtime) changeLimit(ctx context.Context, cb *Callback, verb string, order int, arg string) error {
	chat, actor := cb.Message.Chat.ID, cb.From.ID
	versionRaw, value, hasValue := strings.Cut(arg, ".")
	const stale = "Эти кнопки устарели. Выберите лимит заново."
	version, err := strconv.Atoi(versionRaw)
	if !hasValue || !digits.MatchString(versionRaw) || err != nil {
		return r.showLimit(ctx, chat, actor, order, stale)
	}
	if verb == "lim" && (value == "custom" || value == "unlimited") {
		actual, err := r.Billing.LimitVersion(ctx, order, actor)
		if err != nil {
			return err
		}
		if actual != version {
			return r.showLimit(ctx, chat, actor, order, stale)
		}
		if value == "unlimited" {
			return r.say(ctx, chat, "Разрешить списывать с сохранённой карты за выполненные допработы без ограничения суммы?",
				one("Да, без лимита", "limitok", order, versionRaw+".unlimited"))
		}
		prompt, err := r.API.Send(ctx, chat, "Ответьте на это сообщение: введите лимит в рублях, например 2500 или 2500,50.",
			map[string]bool{"force_reply": true})
		if err != nil {
			return err
		}
		r.stateMu.Lock()
		defer r.stateMu.Unlock()
		if r.limitPrompts == nil {
			r.limitPrompts = make(map[int64]map[int64]limitPrompt)
		}
		if r.limitPrompts[chat] == nil {
			r.limitPrompts[chat] = make(map[int64]limitPrompt)
		}
		r.limitPrompts[chat][prompt.ID] = limitPrompt{order: order, version: version}
		return nil
	}
	unlimited := verb == "limitok" && value == "unlimited"
	if !unlimited && (verb != "lim" || !slices.Contains([]string{"0", "1000", "3000", "5000"}, value)) {
		return services.FlowError("Выберите лимит с помощью кнопок.")
	}
	amount := decimal.Zero
	if !unlimited {
		amount = decimal.RequireFromString(value)
	}
	text, reply := limitConfirmation(amount, unlimited)
	err = r.Billing.SetLimit(ctx, order, callbackAction(cb, text), amount, unlimited, version, nil)
	if errors.Is(err, services.LimitOutdated) {
		return r.showLimit(ctx, chat, actor, order, err.Error())
	}
	if err != nil {
		return err
	}
	r.clearLimitPrompts(chat, order)
	return r.showLimit(ctx, chat, actor, order, reply)
}
func limitConfirmation(amount decimal.Decimal, unlimited bool) (string, string) {
	if unlimited {
		return "Разрешаю оплату выполненных допработ с сохранённой карты без ограничения суммы.", "Согласие на допработы без ограничения суммы сохранено."
	}
	if amount.IsZero() {
		return "Допработы только после отдельного согласования.", "Для допработ потребуется отдельное согласование."
	}
	price := money(amount)
	return "Разрешаю оплату выполненных допработ с сохранённой карты в пределах " + price + ".", "Лимит " + price + " сохранён."
}
func (r *Runtime) limitPromptFor(chat, id int64) (limitPrompt, bool) {
	r.stateMu.Lock()
	defer r.stateMu.Unlock()
	binding, ok := r.limitPrompts[chat][id]
	return binding, ok
}
func (r *Runtime) clearLimitPrompts(chat int64, order int) {
	r.stateMu.Lock()
	defer r.stateMu.Unlock()
	for id, binding := range r.limitPrompts[chat] {
		if binding.order == order {
			delete(r.limitPrompts[chat], id)
		}
	}
	if len(r.limitPrompts[chat]) == 0 {
		delete(r.limitPrompts, chat)
	}
}

func (r *Runtime) customLimit(ctx context.Context, m *Message, binding limitPrompt) error {
	prompt := m.ReplyTo.ID
	value := strings.TrimSpace(m.Text)
	amount, err := decimal.NewFromString(strings.ReplaceAll(value, ",", "."))
	if !limitMoney.MatchString(value) || err != nil {
		return services.FlowError("Введите сумму в рублях, например 2500 или 2500,50.")
	}
	text, _ := limitConfirmation(amount, false)
	reply := "Лимит " + money(amount) + " сохранён."
	action := rules.HumanAction{Actor: m.From.ID, MessageID: m.ID, Event: fmt.Sprintf("msg:%d", m.ID), Text: text + " Введено: " + value}
	err = r.Billing.SetLimit(ctx, binding.order, action, amount, false, binding.version, &prompt)
	if errors.Is(err, services.LimitOutdated) {
		reply = err.Error()
	} else if err != nil {
		return err
	}
	r.clearLimitPrompts(m.Chat.ID, binding.order)
	return r.showLimit(ctx, m.Chat.ID, m.From.ID, binding.order, reply)
}
