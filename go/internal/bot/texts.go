package bot

import (
	"fmt"
	"strconv"
	"strings"

	"github.com/shopspring/decimal"
)

const startConsent = "За диагностику %s после её выполнения пришлём ссылку. На странице оплаты можно сохранить карту по желанию. После ремонта можем прислать итоговый счёт по заказу."
const acceptCheckout = "Согласен получать ссылки на оплату"
const limitInstructions = "Выберите общий лимит на выполненные допработы по этому заказу. В пределах лимита сервис сможет списать оплату с сохранённой карты. «Без лимита» разрешает допработы без верхней границы."
const manualEstimate = "Введите код и количество для каждой позиции с новой строки. Например: %s 1"

func money(value decimal.Decimal) string {
	places := int32(2)
	if value.IsInteger() {
		places = 0
	}
	whole, fraction, _ := strings.Cut(value.StringFixed(places), ".")
	unsigned := strings.TrimPrefix(whole, "-")
	var formatted strings.Builder
	if whole != unsigned {
		formatted.WriteByte('-')
	}
	for i, char := range unsigned {
		if i > 0 && (len(unsigned)-i)%3 == 0 {
			formatted.WriteByte(' ')
		}
		formatted.WriteRune(char)
	}
	if fraction != "" {
		formatted.WriteByte(',')
		formatted.WriteString(fraction)
	}
	return formatted.String() + " ₽"
}
func moneyless(value decimal.Decimal) string { return strings.ReplaceAll(value.String(), ".", ",") }

type Button struct {
	Text     string `json:"text"`
	Callback string `json:"callback_data"`
}
type Keyboard struct {
	Rows [][]Button `json:"inline_keyboard"`
}

func button(text, verb string, order int, arg string) Button {
	return Button{Text: text, Callback: fmt.Sprintf("mk:%s:%d:%s", verb, order, arg)}
}
func keyboard(rows ...[]Button) Keyboard { return Keyboard{Rows: rows} }
func one(text, verb string, order int, arg string) Keyboard {
	return keyboard([]Button{button(text, verb, order, arg)})
}
func limitKeyboard(order, version int) Keyboard {
	prefix := strconv.Itoa(version) + "."
	return keyboard(
		[]Button{button("1 000 ₽", "lim", order, prefix+"1000"), button("3 000 ₽", "lim", order, prefix+"3000"), button("5 000 ₽", "lim", order, prefix+"5000")},
		[]Button{button("Своя сумма", "lim", order, prefix+"custom"), button("Без лимита", "lim", order, prefix+"unlimited")},
		[]Button{button("Только с согласованием", "lim", order, prefix+"0")},
	)
}
