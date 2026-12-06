package bot

import (
	"context"
	"errors"
	"fmt"
	"slices"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/leksika1/master-kassa/go/internal/domain"
	"github.com/leksika1/master-kassa/go/internal/llm"
	"github.com/leksika1/master-kassa/go/internal/services"
	"github.com/shopspring/decimal"
	"github.com/skip2/go-qrcode"
)

var labels = map[string]string{
	domain.Accepted: "принят", domain.DiagnosticsPaid: "диагностика оплачена", domain.EstimateConfirmed: "смета подтверждена",
	domain.InProgress: "в работе", domain.Done: "работы завершены", domain.Paid: "оплачен", domain.Closed: "закрыт",
}

func (r *Runtime) newOrder(ctx context.Context, m *Message) error {
	business, err := r.Orders.Business(ctx)
	if err != nil {
		return err
	}
	if !slices.Contains(business.Masters, m.From.ID) {
		return services.FlowError("Команда доступна мастеру.")
	}
	r.setDialog(m.Chat.ID, &dialog{kind: "name"})
	return r.say(ctx, m.Chat.ID, "Как зовут клиента?", nil)
}
func (r *Runtime) intake(ctx context.Context, m *Message, state *dialog) error {
	switch state.kind {
	case "name":
		name := strings.TrimSpace(m.Text)
		if name == "" || utf8.RuneCountInString(name) > 128 {
			return services.FlowError("Введите имя клиента, до 128 символов.")
		}
		state.name, state.kind = name, "contact"
		return r.say(ctx, m.Chat.ID, "Укажите телефон с кодом страны или email для чека.", nil)
	case "contact":
		if _, err := services.DecodeContact(m.Text); err != nil {
			return err
		}
		state.contact, state.kind = strings.TrimSpace(m.Text), "asset"
		return r.say(ctx, m.Chat.ID, r.Orders.Catalog.Messages.ObjectPrompt, nil)
	}
	order, err := r.Orders.Create(ctx, m.From.ID, state.name, state.contact, m.Text)
	if err != nil {
		return err
	}
	r.setDialog(m.Chat.ID, nil)
	link := "https://t.me/" + r.BotName + "?start=" + order.Token
	png, err := qrcode.Encode(link, qrcode.Medium, 256)
	if err != nil {
		return err
	}
	return r.API.photo(ctx, m.Chat.ID, fmt.Sprintf("Заказ №%d. Передайте клиенту QR или ссылку\n%s", order.ID, link), one("Диагностика готова", "diag", order.ID, ""), png)
}
func (r *Runtime) activeOrders(ctx context.Context, m *Message) error {
	orders, err := r.Orders.MasterOrders(ctx, m.From.ID)
	if err != nil {
		return err
	}
	if len(orders) == 0 {
		return r.say(ctx, m.Chat.ID, "Активных заказов нет.", nil)
	}
	rows := make([][]Button, 0, len(orders))
	for _, order := range orders {
		rows = append(rows, []Button{button(fmt.Sprintf("№%d · %s", order.ID, labels[order.Status]), "open", order.ID, "")})
	}
	return r.say(ctx, m.Chat.ID, "Выберите заказ.", keyboard(rows...))
}
func (r *Runtime) masterAction(ctx context.Context, cb *Callback, verb string, id int, arg string) error {
	chat := cb.Message.Chat.ID
	if verb == "open" {
		return r.openOrder(ctx, chat, id, cb.From.ID)
	}
	order, err := r.Orders.MasterOrder(ctx, id, cb.From.ID)
	if err != nil {
		return err
	}
	switch verb {
	case "diag":
		result, err := r.Billing.DiagnosticsReady(ctx, id, callbackAction(cb, "Диагностика готова"))
		if err != nil {
			return err
		}
		text := "Диагностика отмечена. Ссылку получит клиент, который открыл заказ и согласился получать ссылки."
		if result != nil {
			text = "Оплата диагностики запрошена."
		}
		return r.say(ctx, chat, text, nil)
	case "draft", "edit":
		if order.Status != domain.DiagnosticsPaid {
			return services.FlowError("Эту смету уже нельзя изменить.")
		}
		if verb == "draft" {
			r.setDialog(chat, &dialog{kind: "transcript", order: id, revision: order.Revision})
			return r.say(ctx, chat, "Пришлите список работ голосом или текстом.", keyboard([]Button{manualButton(id)}))
		}
		r.setDialog(chat, &dialog{kind: "manual", order: id, revision: order.Revision})
		catalog := []string{}
		example := ""
		for _, item := range r.Orders.Catalog.Items {
			if item.Diagnostics {
				continue
			}
			if example == "" {
				example = item.Code
			}
			catalog = append(catalog, fmt.Sprintf("%s · %s (%s)", item.Code, item.Name, item.Unit))
		}
		return r.long(ctx, chat, fmt.Sprintf(manualEstimate, example)+"\n\n"+strings.Join(catalog, "\n"), nil)
	case "confirm":
		revision, err := strconv.Atoi(arg)
		if err != nil {
			return err
		}
		if err = r.Orders.Confirm(ctx, id, revision, callbackAction(cb, "Подтвердить смету")); err != nil {
			return err
		}
		return r.say(ctx, chat, "Смета подтверждена.", one("Начать работы", "begin", id, ""))
	case "begin":
		if err := r.Orders.Begin(ctx, id, cb.From.ID); err != nil {
			return err
		}
		return r.say(ctx, chat, "Работы начаты.", keyboard([]Button{button("Работы готовы", "done", id, "")}, []Button{button("Предложить допработы", "x_new", id, "")}))
	case "done":
		if _, err := r.Billing.FinishWork(ctx, id, callbackAction(cb, "Работы готовы")); err != nil {
			return err
		}
		return r.say(ctx, chat, "Работы завершены. Клиенту предложена оплата.", nil)
	case "close":
		if err := r.Orders.Close(ctx, id, cb.From.ID); err != nil {
			return err
		}
		return r.say(ctx, chat, "Заказ закрыт.", nil)
	}
	return nil
}

func (r *Runtime) openOrder(ctx context.Context, chat int64, id int, actor int64) error {
	order, view, declined, err := r.Billing.MasterOrderView(ctx, id, actor)
	if err != nil {
		return err
	}
	options := map[string][2]string{
		domain.Accepted: {"Диагностика готова", "diag"}, domain.DiagnosticsPaid: {"Подготовить смету", "draft"},
		domain.EstimateConfirmed: {"Начать работы", "begin"}, domain.InProgress: {"Работы готовы", "done"}, domain.Paid: {"Закрыть заказ", "close"},
	}
	var rows [][]Button
	if option, ok := options[order.Status]; ok {
		rows = append(rows, []Button{button(option[0], option[1], id, "")})
	}
	switch order.Status {
	case domain.DiagnosticsPaid:
		rows = append(rows, []Button{manualButton(id)})
	case domain.InProgress:
		rows = append(rows, []Button{button("Предложить допработы", "x_new", id, "")})
	}
	for _, draft := range declined {
		version, ok := domain.Int(draft.Details["offer_version"])
		if draft.Amount == nil || !ok {
			continue
		}
		label := "Запросить оплату снова · " + money(*draft.Amount)
		rows = append(rows, []Button{button(label, "x_reoffer", id, fmt.Sprintf("%d.%d", draft.ID, version))})
	}
	text := fmt.Sprintf("Заказ №%d · %s", id, labels[order.Status]) + masterCheckoutHint(view.Kind, r.BotName, order.Token)
	var markup any
	if len(rows) > 0 {
		markup = keyboard(rows...)
	}
	return r.say(ctx, chat, text, markup)
}

func manualButton(order int) Button { return button("Ввести вручную", "edit", order, "") }

func masterCheckoutHint(kind, botName, token string) string {
	hint := map[string]string{
		"checkout":              "Клиенту доступна ссылка на оплату.",
		"checkout_processing":   "Проверяем статус оплаты.",
		"final_offer":           "Клиент может выбрать способ оплаты в заказе.",
		"payment_failed_client": "Оплата отменена. Клиент может запросить новую ссылку в заказе.",
	}[kind]
	if hint == "" {
		return ""
	}
	if kind == "checkout_processing" {
		return "\n" + hint
	}
	return "\n" + hint + "\nСсылка на заказ для клиента\nhttps://t.me/" + botName + "?start=" + token
}

func (r *Runtime) showDraft(ctx context.Context, chat int64, order int, draft services.Draft) error {
	parts := []string{fmt.Sprintf("Смета по заказу №%d", order)}
	for _, line := range draft.Lines {
		parts = append(parts, fmt.Sprintf("%s · %s %s · %s", line.Name, moneyless(line.Quantity), line.Unit, money(line.Total)))
	}
	parts = append(parts, "Итого "+money(domain.Total(draft.Lines)))
	if len(draft.Unmatched) > 0 {
		parts = append(parts, "Уточните позиции\n"+strings.Join(draft.Unmatched, "\n"))
	}
	buttons := []Button{}
	if len(draft.Lines) > 0 && len(draft.Unmatched) == 0 {
		buttons = append(buttons, button("Подтвердить", "confirm", order, strconv.Itoa(draft.Revision)))
	}
	buttons = append(buttons, button("Изменить", "edit", order, ""))
	return r.long(ctx, chat, strings.Join(parts, "\n"), keyboard(buttons))
}

func (r *Runtime) transcript(ctx context.Context, m *Message, state *dialog) error {
	if err := llm.Admit(ctx); err != nil {
		return err
	}
	transcript := m.Text
	var at *time.Time
	if m.Voice != nil {
		if _, err := r.Orders.MasterOrder(ctx, state.order, m.From.ID); err != nil {
			return err
		}
		started := time.Now().UTC()
		at = &started
		if m.Voice.Duration > 240 || m.Voice.FileSize > 19_000_000 {
			return services.FlowError("Пришлите запись до 4 минут или список работ текстом.")
		}
		audio, err := r.API.download(ctx, m.Voice.FileID)
		if err != nil {
			return err
		}
		transcript, err = r.Speech.Transcribe(ctx, audio)
		if err != nil {
			return services.FlowError(err.Error())
		}
	}
	draft, err := r.Orders.ProposeTranscript(ctx, state.order, m.From.ID, transcript, at)
	if err != nil {
		var parseErr llm.ParseError
		if errors.As(err, &parseErr) {
			return r.say(ctx, m.Chat.ID, parseErr.Error(), keyboard([]Button{manualButton(state.order)}))
		}
		return err
	}
	r.setDialog(m.Chat.ID, nil)
	return r.showDraft(ctx, m.Chat.ID, state.order, draft)
}
func (r *Runtime) manual(ctx context.Context, m *Message, state *dialog) error {
	var requests []domain.Request
	const invalid = services.FlowError("Введите в каждой строке код позиции и количество через пробел.")
	for _, line := range strings.Split(strings.TrimSpace(m.Text), "\n") {
		fields := strings.Fields(line)
		if len(fields) != 2 {
			return invalid
		}
		quantity, err := decimal.NewFromString(strings.ReplaceAll(fields[1], ",", "."))
		if err != nil {
			return invalid
		}
		requests = append(requests, domain.Request{Code: strings.ToUpper(fields[0]), Quantity: quantity})
	}
	draft, err := r.Orders.Propose(ctx, state.order, m.From.ID, requests, nil, nil, &state.revision)
	if err != nil {
		return err
	}
	r.setDialog(m.Chat.ID, nil)
	return r.showDraft(ctx, m.Chat.ID, state.order, draft)
}
