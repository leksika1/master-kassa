package domain

import (
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"strconv"
	"strings"
	"unicode/utf8"

	"github.com/shopspring/decimal"
)

var MaxAmount = decimal.RequireFromString("999999999999.99")
var maxQuantity = decimal.NewFromInt(10000)

type Amount struct {
	Value    string `json:"value"`
	Currency string `json:"currency"`
}

func AmountOf(d decimal.Decimal) Amount     { return Amount{d.StringFixed(2), "RUB"} }
func Rub(d decimal.Decimal) decimal.Decimal { return d.Round(2) }
func ValidMoney(d decimal.Decimal) bool {
	return d.IsPositive() && fitsDecimal(d, 12, 2)
}
func ValidQuantity(d decimal.Decimal) bool {
	return d.IsPositive() && fitsDecimal(d, 5, 3) && d.LessThanOrEqual(maxQuantity)
}

func fitsDecimal(d decimal.Decimal, whole, fractional int64) bool {
	// Check the scale before arithmetic can expand an out-of-range exponent.
	digits := d.Coefficient().String()
	length := int64(len(digits))
	scale := int64(d.Exponent())
	trailingZeros := length - int64(len(strings.TrimRight(digits, "0")))
	return length+scale <= whole && scale+trailingZeros >= -fractional
}

func Decimal(v any) (decimal.Decimal, error) {
	switch x := v.(type) {
	case string:
		return decimal.NewFromString(x)
	case json.Number:
		return decimal.NewFromString(x.String())
	case int:
		return decimal.NewFromInt(int64(x)), nil
	case int64:
		return decimal.NewFromInt(x), nil
	case decimal.Decimal:
		return x, nil
	default:
		return decimal.Zero, errors.New("invalid decimal")
	}
}

func ParseAmount(v any) (decimal.Decimal, error) {
	if a, ok := v.(Amount); ok {
		v = map[string]any{"value": a.Value, "currency": a.Currency}
	}
	m, ok := v.(map[string]any)
	if !ok || m["currency"] != "RUB" {
		return decimal.Zero, errors.New("expected RUB amount")
	}
	if n, ok := m["value"].(json.Number); ok && strings.ContainsAny(n.String(), ".eE") {
		return decimal.Zero, errors.New("invalid amount")
	}
	d, err := Decimal(m["value"])
	if err != nil || !ValidMoney(d) {
		return decimal.Zero, errors.New("invalid amount")
	}
	return d, nil
}

type Line struct {
	Code, Name       string
	Quantity         decimal.Decimal
	Unit             string
	UnitPrice, Total decimal.Decimal
	VATCode          int
	PaymentSubject   string
}

// QuantityTotals validates both an individual line and the accumulated quantity of its code.
type QuantityTotals map[string]decimal.Decimal

func (totals QuantityTotals) Add(code string, quantity decimal.Decimal, allowed func(decimal.Decimal) bool) bool {
	if !allowed(quantity) {
		return false
	}
	sum := totals[code].Add(quantity)
	if !allowed(sum) {
		return false
	}
	totals[code] = sum
	return true
}

type Request struct {
	Code     string
	Quantity decimal.Decimal
}

func Total(lines []Line) decimal.Decimal {
	sum := decimal.Zero
	for _, line := range lines {
		sum = sum.Add(line.Total)
	}
	return sum
}

type Contact struct {
	Email string `json:"email,omitempty"`
	Phone string `json:"phone,omitempty"`
}
type ReceiptItem struct {
	Description    string `json:"description"`
	Amount         Amount `json:"amount"`
	Quantity       int64  `json:"quantity"`
	Measure        string `json:"measure"`
	VATCode        int    `json:"vat_code"`
	PaymentSubject string `json:"payment_subject"`
	PaymentMode    string `json:"payment_mode"`
}
type Receipt struct {
	Customer      Contact       `json:"customer"`
	Items         []ReceiptItem `json:"items"`
	TaxSystemCode int           `json:"tax_system_code"`
	Internet      bool          `json:"internet"`
}
type CartItem struct {
	Description string `json:"description"`
	Price       Amount `json:"price"`
	Quantity    int64  `json:"quantity"`
}

var email = regexp.MustCompile(`^[^\s@]+@[^\s@]+\.[^\s@]+$`)
var phone = regexp.MustCompile(`^[1-9][0-9]{6,14}$`)
var price = regexp.MustCompile(`^[0-9]{1,12}\.[0-9]{2}$`)

func (c Contact) Valid() bool {
	return (c.Email != "" || c.Phone != "") && (c.Email == "" || email.MatchString(c.Email)) &&
		(c.Phone == "" || phone.MatchString(c.Phone))
}
func SubjectValid(s string) bool { return s == "service" || s == "commodity" }

func (r Receipt) Check(expected decimal.Decimal) error {
	if !r.Customer.Valid() || len(r.Items) < 1 || len(r.Items) > 100 || !r.Internet || r.TaxSystemCode < 1 || r.TaxSystemCode > 6 {
		return errors.New("invalid receipt")
	}
	sum := decimal.Zero
	for _, item := range r.Items {
		if strings.TrimSpace(item.Description) == "" || utf8.RuneCountInString(item.Description) > 128 ||
			item.Quantity < 1 || item.Measure != "piece" || item.VATCode < 1 || item.VATCode > 12 ||
			!SubjectValid(item.PaymentSubject) || item.PaymentMode != "full_payment" || !price.MatchString(item.Amount.Value) {
			return errors.New("invalid receipt item")
		}
		d, err := ParseAmount(item.Amount)
		if err != nil {
			return err
		}
		sum = sum.Add(d.Mul(decimal.NewFromInt(item.Quantity)))
	}
	if !sum.Equal(expected) {
		return errors.New("receipt total does not match amount")
	}
	return nil
}

func BuildReceipt(lines []Line, contact Contact, tax int) (Receipt, error) {
	r := Receipt{Customer: contact, TaxSystemCode: tax, Internet: true}
	for _, line := range lines {
		description, quantity, price := line.Name, line.Quantity.IntPart(), line.UnitPrice
		if !line.Quantity.IsInteger() {
			suffix := ", " + strings.ReplaceAll(line.Quantity.String(), ".", ",") + " " + line.Unit
			length := 128 - utf8.RuneCountInString(suffix)
			if length < 0 {
				return Receipt{}, errors.New("invalid receipt description")
			}
			prefix := []rune(description)
			if len(prefix) > length {
				prefix = prefix[:length]
			}
			description = strings.TrimRightFunc(string(prefix), func(r rune) bool { return strings.TrimSpace(string(r)) == "" }) + suffix
			quantity, price = 1, line.Total
		}
		r.Items = append(r.Items, ReceiptItem{description, AmountOf(price), quantity, "piece", line.VATCode, line.PaymentSubject, "full_payment"})
	}
	return r, r.Check(Total(lines))
}

func (r Receipt) Cart() []CartItem {
	cart := make([]CartItem, 0, len(r.Items))
	for _, item := range r.Items {
		cart = append(cart, CartItem{item.Description, item.Amount, item.Quantity})
	}
	return cart
}

func Int(v any) (int, bool) {
	switch n := v.(type) {
	case int:
		return n, true
	case json.Number:
		value, err := strconv.Atoi(n.String())
		return value, err == nil
	}
	return 0, false
}

func CheckLine(code string, quantity, price decimal.Decimal) (decimal.Decimal, error) {
	if !ValidQuantity(quantity) {
		return decimal.Zero, fmt.Errorf("Недопустимое количество для «%s».", code)
	}
	total := Rub(price.Mul(quantity))
	if !total.IsPositive() {
		return decimal.Zero, fmt.Errorf("Стоимость строки «%s» меньше копейки.", code)
	}
	return total, nil
}
