package claims

import (
	"encoding/json"
	"fmt"
	"strconv"
	"strings"
)

var decisions = map[string]string{
	refundFull:    "Полный возврат платежа",
	refundPartial: "Частичный возврат",
	redo:          "Переделать работу без возврата",
	reject:        "Отказать по претензии",
	review:        "Нужна ручная проверка",
}

func proposalCard(data Fields) (string, Keyboard) {
	ref, version := field[int64](data, "claim_id"), field[int](data, "version")
	paymentRef := field[int64](data, "payment_ref")
	text := []string{
		fmt.Sprintf("Претензия №%d", ref),
		"Клиент: " + field[string](data, "complaint"),
		"Предложение: " + decisions[field[string](data, "decision")],
		field[string](data, "owner_text"),
	}
	if label := field[string](data, "payment_label"); label != "" {
		text = append(text, "Платёж "+label)
	}
	coverage := field[map[string]lineWarranty](data, "line_warranties")
	rule := field[*namedWarranty](data, "warranty")
	if len(coverage) == 0 {
		if rule != nil {
			text = append(text, fmt.Sprintf("Гарантия по основанию предложения (%s, %d дн.): %s", rule.Category, rule.Days, rule.Conditions))
		} else {
			text = append(text, "Гарантийное основание не определено.")
		}
	}
	if amount := field[string](data, "amount"); amount != "" {
		value, _ := parseDecimal(amount)
		text = append(text, "Сумма возврата: "+formatMoney(value))
		if field[bool](data, "exceeds_threshold") {
			text = append(text, "Сумма выше порога из настроек сервиса.")
		}
	}
	if len(coverage) != 0 {
		text = append(text, warrantyText(coverage, field[[]int](data, "line_indexes"), field[map[string]namedWarranty](data, "warranty_rules"))...)
	} else {
		for _, line := range field[[]string](data, "lines") {
			text = append(text, "• "+line+" — срок неизвестен")
		}
	}
	var buttons []Button
	var rows Keyboard
	if field[string](data, "state") == proposed {
		if needsWarrantyDecision(data) {
			text = append(text, "Для возврата по этим позициям требуется отдельное решение владельца.")
			label := fmt.Sprintf("Возврат по №%d с исключением", paymentRef)
			rows = append(rows, []Button{button(label, "exception", ref, version, paymentRef)})
		} else {
			label := "Подтвердить"
			if paymentRef != 0 {
				label = fmt.Sprintf("Возврат по №%d", paymentRef)
			}
			buttons = append(buttons, button(label, "approve", ref, version, paymentRef))
		}
	}
	if paymentRef != 0 {
		buttons = append(buttons, button("Изменить", "edit", ref, version, 0))
	}
	buttons = append(buttons, button("Отклонить", "reject", ref, version, 0))
	rows = append(rows, buttons, []Button{button("Выбрать платёж", "payments", ref, version, 0)})
	return strings.Join(text, "\n"), rows
}

func warrantyText(coverage map[string]lineWarranty, indexes []int, rules map[string]namedWarranty) []string {
	var terms, lines []string
	seen := make(map[string]bool)
	for _, index := range indexes {
		line := coverage[strconv.Itoa(index)]
		category := "категория неизвестна"
		if line.Category != nil && *line.Category != "" {
			category = *line.Category
			if rule, exists := rules[category]; exists && !seen[category] {
				terms = append(terms, fmt.Sprintf("Гарантия (%s, %d дн.): %s", category, rule.Days, rule.Conditions))
				seen[category] = true
			}
		}
		status := "Срок неизвестен"
		if line.Within != nil {
			status = "Вне срока"
			if *line.Within {
				status = "В пределах срока"
			}
		}
		period := ""
		if line.Days != nil {
			period = fmt.Sprintf(", %d дн.", *line.Days)
		}
		if line.End != nil && line.Start != nil {
			period += ", " + truncate(*line.Start, 10) + " — " + truncate(*line.End, 10)
		}
		lines = append(lines, fmt.Sprintf("• %s — %s (%s%s)", line.Description, status, category, period))
	}
	terms = append(terms, "Срок гарантии по выбранным позициям")
	return append(terms, lines...)
}

type RenderedMessage struct {
	Text     string
	Keyboard Keyboard
}

// RenderNotification mirrors bot.notifications.render and the claim-card
// delivery split. The caller sends every part before marking the row delivered.
// A false match delegates unrelated notification kinds to the shared sender.
func RenderNotification(notification Notification) ([]RenderedMessage, bool) {
	data := notification.Data
	claimID := field[int64](data, "claim_id")
	prefix := ""
	if claimID != 0 {
		prefix = fmt.Sprintf("Претензия №%d. ", claimID)
	}
	var text string
	var controls Keyboard
	switch notification.Kind {
	case "claim_proposal":
		text, markup := proposalCard(data)
		text = fmt.Sprintf("Заказ №%d. %s", notification.OrderID, text)
		return splitCard(text, markup), true
	case "claim_resolution":
		decision := field[string](data, "decision")
		text = fmt.Sprintf("Заказ №%d. Претензия №%d. %s", notification.OrderID, claimID, claimResolutionText(notification.OrderID, decision))
		if decision == redo {
			controls = Keyboard{{button("Запросить время", "visit", claimID, 0, 0)}}
		}
	case "claim_redo_master", "claim_visit_request":
		text = "Клиент просит согласовать время повторного осмотра."
		if notification.Kind == "claim_redo_master" {
			text = fmt.Sprintf("По претензии №%d согласован повторный осмотр.", claimID)
		}
		text = fmt.Sprintf("Заказ №%d. %s", notification.OrderID, text)
		controls = Keyboard{{button("Предложить время", "suggest_visit", claimID, 0, 0)}}
	case "claim_visit_time":
		text = fmt.Sprintf("Заказ №%d. Мастер предлагает время повторного осмотра\n%s", notification.OrderID, field[string](data, "time"))
	case "refund_status":
		amount, _ := parseDecimal(field[string](data, "amount"))
		status := "отменён."
		if field[string](data, "status") == succeeded {
			status = "выполнен."
		}
		text = prefix + "Возврат " + formatMoney(amount) + " " + status + fiscalSuffix(data)
	case "refund_manual":
		amount, _ := parseDecimal(field[string](data, "amount"))
		text = fmt.Sprintf("%sПроверьте возврат %s вручную в ЮKassa. Код операции %s.",
			prefix, formatMoney(amount), field[string](data, "operation_key"))
	case "external_refund_review":
		payment := field[int64](data, "payment_op_id")
		text = fmt.Sprintf("Не удалось определить позиции внешнего возврата по платежу №%d. "+
			"Проверьте возврат в ЮKassa и укажите номера позиций исходного чека, начиная с 1:\n"+
			"/reconcile_refund %d %s 1,2 (замените 1,2 фактическими номерами). До сверки новые возвраты заблокированы.",
			payment, payment, field[string](data, "refund_id"))
	case "refund_receipt":
		text = "ЮKassa сообщила об ошибке регистрации чека возврата."
		if field[string](data, "status") == succeeded {
			text = "Чек возврата зарегистрирован."
		}
		text = prefix + text + fiscalSuffix(data)
	default:
		return nil, false
	}
	return []RenderedMessage{{Text: text, Keyboard: controls}}, true
}

func fiscalSuffix(data Fields) string {
	fiscal := field[string](data, "fiscal")
	if fiscal == "" {
		if number := field[json.Number](data, "fiscal"); number != "" && number != "0" {
			fiscal = number.String()
		}
	}
	if fiscal == "" {
		return ""
	}
	return " Фискальный документ №" + fiscal + "."
}

func splitCard(text string, markup Keyboard) []RenderedMessage {
	const limit = 2000 // Each code point can occupy two UTF-16 code units.
	runes := []rune(text)
	var result []RenderedMessage
	for len(runes) > limit {
		end := limit
		for index := limit - 1; index >= limit/2; index-- {
			if runes[index] == '\n' {
				end = index
				break
			}
		}
		result = append(result, RenderedMessage{Text: string(runes[:end])})
		runes = runes[end:]
		for len(runes) > 0 && runes[0] == '\n' {
			runes = runes[1:]
		}
	}
	return append(result, RenderedMessage{Text: string(runes), Keyboard: markup})
}
