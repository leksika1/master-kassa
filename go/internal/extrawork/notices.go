package extrawork

import (
	"context"
	"encoding/json"
	"fmt"
)

type Button struct {
	Text         string `json:"text"`
	CallbackData string `json:"callback_data"`
}

type Markup struct {
	InlineKeyboard [][]Button `json:"inline_keyboard,omitempty"`
	ForceReply     bool       `json:"force_reply,omitempty"`
}

func button(text, verb string, orderID int64, arg string) Button {
	return Button{Text: text, CallbackData: fmt.Sprintf("mk:%s:%d:%s", verb, orderID, arg)}
}

type noticeButton [3]string

func enqueue(ctx context.Context, tx Tx, orderID, recipient int64, kind, suffix string, data Details) error {
	if recipient == 0 {
		return nil
	}
	return tx.Notify(ctx, Notification{OrderID: orderID, Recipient: recipient, Kind: kind,
		Key: fmt.Sprintf("%d:%s:%s", orderID, kind, suffix), Data: data})
}

func tell(ctx context.Context, tx Tx, orderID, recipient int64, key, text string, buttons []noticeButton, offer string) error {
	const chunk = 3500
	remaining := []rune(text)
	for i := 0; len(remaining) > 0; i++ {
		end := min(len(remaining), chunk)
		data := Details{"text": string(remaining[:end]), "buttons": []noticeButton{}, "offer": nil}
		remaining = remaining[end:]
		if len(remaining) == 0 {
			if len(buttons) > 0 {
				data["buttons"] = buttons
			}
			if offer != "" {
				data["offer"] = offer
			}
		}
		if err := enqueue(ctx, tx, orderID, recipient, NoticeKind, fmt.Sprintf("%s:%d", key, i), data); err != nil {
			return err
		}
	}
	return nil
}

// RenderNotice mirrors bot.notifications.render for extra_work. Delivery sets
// delivered_at and writes the sent Telegram ID to data.message_id when data.offer is present.
func RenderNotice(event Notification) (string, Markup, bool, error) {
	if event.Kind != NoticeKind {
		return "", Markup{}, false, nil
	}
	var buttons []noticeButton
	raw, err := json.Marshal(event.Data["buttons"])
	if err != nil {
		return "", Markup{}, true, err
	}
	if err := json.Unmarshal(raw, &buttons); err != nil {
		return "", Markup{}, true, err
	}
	markup := Markup{}
	for _, b := range buttons {
		markup.InlineKeyboard = append(markup.InlineKeyboard, []Button{button(b[0], b[1], event.OrderID, b[2])})
	}
	return fmt.Sprintf("Заказ №%d. %s", event.OrderID, event.Data.text("text")), markup, true, nil
}

func offerButtons(target string) []noticeButton {
	return []noticeButton{{"Согласен", "x_yes", target}, {"Отказаться", "x_no", target}, {"Написать ответ", "x_reply", target}}
}

func terms(draft *Approval) string {
	amount := money(draft.amount())
	if draft.Details.flag("done") {
		return fmt.Sprintf("Работы уже выполнены. Подтвердите получение ссылки на оплату %s.", amount)
	}
	if draft.Details.text("mode") == cardMode {
		card := "сохранённой карты"
		if last4 := draft.Details.text("last4"); last4 != "" {
			card = "карты •" + last4
		}
		return fmt.Sprintf("После выполнения спишем %s с %s. Если платёж отменится, пришлём ссылку.", amount, card)
	}
	return fmt.Sprintf("После выполнения пришлём ссылку на оплату %s.", amount)
}

func offer(ctx context.Context, tx Tx, order Order, client Client, draft *Approval, rows []Line, method *SavedMethod, generated string) error {
	version := draft.Details.id("offer_version") + 1
	mode := linkMode
	details := Details{"offer_version": version, "card": nil, "last4": nil}
	if method != nil {
		mode = cardMode
		details["card"] = cardKey(*method)
		if method.Last4 != "" {
			details["last4"] = method.Last4
		}
	}
	details["mode"] = mode
	if err := changeState(ctx, tx, draft, awaiting, details); err != nil {
		return err
	}
	intro := "Мастер сообщил: " + truncate(draft.Details.text("finding"), 700)
	if generated != "" {
		intro += "\n" + generated
	}
	target := (OfferRef{OrderID: order.ID, DraftID: draft.ID, Version: version}).target()
	text := fmt.Sprintf("%s\n\n%s\n\n%s\nСогласны? Ответьте на это сообщение или нажмите кнопку.", intro, itemsText(rows), terms(draft))
	if err := tell(ctx, tx, order.ID, client.TGID, "offer:"+target, text, offerButtons(target), target); err != nil {
		return err
	}
	reason := "explanation_template"
	if generated != "" {
		reason = "explanation_selected"
	}
	if err := audit(ctx, tx, order.ID, reason, true); err != nil {
		return err
	}
	return audit(ctx, tx, order.ID, "consent_requested_"+mode, true)
}

func ready(ctx context.Context, tx Tx, order Order, draft *Approval) error {
	return tell(ctx, tx, order.ID, order.MasterTGID, fmt.Sprintf("ready:%d", draft.ID),
		fmt.Sprintf("Допработы на %s согласованы. Отметьте выполнение, когда они будут готовы.", money(draft.amount())),
		[]noticeButton{{"Допработы выполнены", "x_done", fmt.Sprint(draft.ID)}}, "")
}
