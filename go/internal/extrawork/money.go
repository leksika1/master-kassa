package extrawork

import (
	"fmt"
	"regexp"
	"strings"

	"github.com/leksika1/master-kassa/go/internal/domain"
	"github.com/shopspring/decimal"
)

var (
	maxAmount    = decimal.RequireFromString("999999999999.99")
	maxQuantity  = decimal.NewFromInt(10000)
	contactEmail = regexp.MustCompile(`^[^\t-\r\x{85}@\p{Z}]+@[^\t-\r\x{85}@\p{Z}]+\.[^\t-\r\x{85}@\p{Z}]+$`)
	contactPhone = regexp.MustCompile(`^[1-9][0-9]{6,14}$`)
)

func (s *Service) estimate(items []ParsedItem) ([]Line, error) {
	if len(items) < 1 || len(items) > 100 {
		return nil, FlowError("В смете должно быть от 1 до 100 позиций.")
	}
	lines := make([]Line, 0, len(items))
	totals := make(domain.QuantityTotals)
	for _, item := range items {
		entry, ok := s.catalog.Lookup(item.Code)
		if !ok {
			return nil, FlowError(fmt.Sprintf("Неизвестный код «%s».", item.Code))
		}
		if !totals.Add(item.Code, item.Quantity, func(q decimal.Decimal) bool { return s.allowsQuantity(item.Code, q) }) {
			return nil, FlowError(fmt.Sprintf("Недопустимое количество для «%s».", item.Code))
		}
		amount := entry.Price.Mul(item.Quantity).Round(2)
		if !amount.IsPositive() {
			return nil, FlowError(fmt.Sprintf("Стоимость строки «%s» меньше копейки.", item.Code))
		}
		lines = append(lines, Line{Code: item.Code, Name: entry.Name, Unit: entry.Unit,
			Quantity: item.Quantity, UnitPrice: entry.Price, Total: amount,
			VATCode: entry.VATCode, PaymentSubject: entry.PaymentSubject, Status: proposed})
	}
	if total(lines).GreaterThan(maxAmount) {
		return nil, FlowError("Итог сметы превышает допустимую сумму.")
	}
	return lines, nil
}

func (s *Service) checkDraftQuantities(lines []Line) error {
	totals := make(domain.QuantityTotals)
	for _, line := range lines {
		item, ok := s.catalog.Lookup(line.Code)
		if !ok {
			return FlowError(fmt.Sprintf("Неизвестный код «%s».", line.Code))
		}
		if !totals.Add(line.Code, line.Quantity, func(q decimal.Decimal) bool { return s.allowsQuantity(line.Code, q) }) {
			return FlowError(fmt.Sprintf("Недопустимое количество для «%s».", line.Code))
		}
		if line.Unit != item.Unit {
			return FlowError(fmt.Sprintf("Уточните единицу измерения для «%s».", line.Code))
		}
	}
	return nil
}
func (s *Service) allowsQuantity(code string, q decimal.Decimal) bool {
	if !validQuantity(q) {
		return false
	}
	if catalog, ok := s.catalog.(interface {
		AllowsQuantity(string, decimal.Decimal) bool
	}); ok {
		return catalog.AllowsQuantity(code, q)
	}
	return true
}
func validQuantity(q decimal.Decimal) bool {
	if !q.IsPositive() {
		return false
	}
	digits := q.Coefficient().String()
	scale := int64(q.Exponent())
	return int64(len(digits))+scale <= 5 &&
		scale+int64(len(digits)-len(strings.TrimRight(digits, "0"))) >= -3 &&
		q.LessThanOrEqual(maxQuantity)
}

func total(lines []Line) decimal.Decimal {
	amount := decimal.Zero
	for _, line := range lines {
		amount = amount.Add(line.Total)
	}
	return amount
}

// fixedDecimal preserves the scale of a positive selected quantity in the evidence JSON.
func fixedDecimal(value decimal.Decimal) string {
	exp := value.Exponent()
	if exp < 0 {
		return value.StringFixed(-exp)
	}
	if exp > 0 {
		digits := value.Coefficient().String()
		mantissa := digits[:1]
		if len(digits) > 1 {
			mantissa += "." + digits[1:]
		}
		return fmt.Sprintf("%sE+%d", mantissa, int64(exp)+int64(len(digits))-1)
	}
	return value.String()
}

func money(value decimal.Decimal) string {
	places := int32(2)
	if value.IsInteger() {
		places = 0
	}
	whole, fraction, _ := strings.Cut(value.Abs().StringFixed(places), ".")
	for i := len(whole) - 3; i > 0; i -= 3 {
		whole = whole[:i] + " " + whole[i:]
	}
	if fraction != "" {
		whole += "," + fraction
	}
	if value.IsNegative() {
		whole = "-" + whole
	}
	return whole + " ₽"
}

func quantityText(value decimal.Decimal) string {
	return strings.ReplaceAll(value.String(), ".", ",")
}

func itemsText(lines []Line) string {
	items := make([]string, 0, len(lines))
	for _, line := range lines {
		items = append(items, fmt.Sprintf("%s · %s %s · %s", line.Name, quantityText(line.Quantity), line.Unit, money(line.Total)))
	}
	return strings.Join(items, "\n")
}

func truncate(text string, n int) string {
	if n <= 0 {
		return ""
	}
	runes := []rune(text)
	if len(runes) > n {
		return string(runes[:n])
	}
	return text
}

type Receipt struct {
	Customer      Contact       `json:"customer"`
	Items         []ReceiptItem `json:"items"`
	TaxSystemCode int           `json:"tax_system_code"`
	Internet      bool          `json:"internet"`
}

type Contact struct {
	Email string `json:"email,omitempty"`
	Phone string `json:"phone,omitempty"`
}

type ReceiptItem struct {
	Description    string        `json:"description"`
	Amount         ReceiptAmount `json:"amount"`
	Quantity       int64         `json:"quantity"`
	Measure        string        `json:"measure"`
	VATCode        int           `json:"vat_code"`
	PaymentSubject string        `json:"payment_subject"`
	PaymentMode    string        `json:"payment_mode"`
}

type ReceiptAmount struct {
	Value    string `json:"value"`
	Currency string `json:"currency"`
}

// ReceiptFor mirrors domain.receipt.receipt_for for the Guard adapter and this service.
func ReceiptFor(lines []Line, client Client, taxSystem int) (Receipt, error) {
	if client.Email == "" && client.Phone == "" || client.Email != "" && !contactEmail.MatchString(client.Email) ||
		client.Phone != "" && !contactPhone.MatchString(client.Phone) || taxSystem < 1 || taxSystem > 6 ||
		len(lines) == 0 || len(lines) > 100 {
		return Receipt{}, ReceiptError("Проверьте контакт, позиции и итог чека.")
	}
	receipt := Receipt{Customer: Contact{Email: client.Email, Phone: client.Phone}, TaxSystemCode: taxSystem, Internet: true}
	var sum decimal.Decimal
	for _, line := range lines {
		description, qty, amount := line.Name, line.Quantity.IntPart(), line.UnitPrice
		if !line.Quantity.IsInteger() {
			suffix := ", " + quantityText(line.Quantity) + " " + line.Unit
			description = strings.TrimRightFunc(truncate(description, 128-len([]rune(suffix))), pythonSpace) + suffix
			qty, amount = 1, line.Total
		}
		if strings.TrimFunc(description, pythonSpace) == "" || len([]rune(description)) > 128 || qty < 1 ||
			line.VATCode < 1 || line.VATCode > 12 || (line.PaymentSubject != "service" && line.PaymentSubject != "commodity") ||
			!amount.IsPositive() || amount.GreaterThan(maxAmount) || !amount.Equal(amount.Round(2)) {
			return Receipt{}, ReceiptError("Проверьте контакт, позиции и итог чека.")
		}
		sum = sum.Add(amount.Mul(decimal.NewFromInt(qty)))
		receipt.Items = append(receipt.Items, ReceiptItem{Description: description, Quantity: qty,
			Amount: ReceiptAmount{Value: amount.StringFixed(2), Currency: "RUB"}, Measure: "piece", VATCode: line.VATCode,
			PaymentSubject: line.PaymentSubject, PaymentMode: "full_payment"})
	}
	if !sum.Equal(total(lines)) {
		return Receipt{}, ReceiptError("Проверьте контакт, позиции и итог чека.")
	}
	return receipt, nil
}
