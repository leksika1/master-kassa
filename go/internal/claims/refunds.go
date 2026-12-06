package claims

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"regexp"
	"slices"
	"strings"
	"unicode"
	"unicode/utf8"
)

type receiptItem struct {
	Description    string        `json:"description"`
	Amount         receiptAmount `json:"amount"`
	Quantity       int64         `json:"quantity"`
	Measure        string        `json:"measure"`
	VATCode        int           `json:"vat_code"`
	PaymentSubject string        `json:"payment_subject"`
	PaymentMode    string        `json:"payment_mode"`
}

type receiptAmount struct {
	Value    string `json:"value"`
	Currency string `json:"currency"`
}

var (
	receiptValue = regexp.MustCompile(`^\p{Nd}{1,12}\.\p{Nd}{2}$`)
	receiptEmail = regexp.MustCompile(`^[^\s\p{Z}\x{85}@]+@[^\s\p{Z}\x{85}@]+\.[^\s\p{Z}\x{85}@]+$`)
	receiptPhone = regexp.MustCompile(`^[1-9][0-9]{6,14}$`)
)

func checkItems(items []receiptItem) (Money, bool) {
	if len(items) < 1 || len(items) > 100 {
		return 0, false
	}
	var total Money
	for _, item := range items {
		if strings.TrimSpace(item.Description) == "" || utf8.RuneCountInString(item.Description) > 128 ||
			item.Amount.Currency != "RUB" || !receiptValue.MatchString(item.Amount.Value) ||
			item.Quantity < 1 || item.Measure != "piece" || item.VATCode < 1 || item.VATCode > 12 ||
			(item.PaymentSubject != "commodity" && item.PaymentSubject != "service") || item.PaymentMode != "full_payment" {
			return 0, false
		}
		unit, err := parseDecimal(item.Amount.Value)
		if err != nil || unit <= 0 || item.Quantity > int64((Money(math.MaxInt64)-total)/unit) {
			return 0, false
		}
		total += unit * Money(item.Quantity)
	}
	return total, true
}

func checkReceiptHeader(receipt Fields) bool {
	customer := field[Fields](receipt, "customer")
	hasContact := false
	for key, value := range customer {
		var pattern *regexp.Regexp
		switch key {
		case "email":
			pattern = receiptEmail
		case "phone":
			pattern = receiptPhone
		default:
			return false
		}
		if !isNull(value) {
			var contact string
			if json.Unmarshal(value, &contact) != nil || !pattern.MatchString(contact) {
				return false
			}
			hasContact = true
		}
	}
	tax := field[int](receipt, "tax_system_code")
	return len(receipt) == 4 && hasContact && tax >= 1 && tax <= 6 && field[bool](receipt, "internet")
}

func receiptItems(receipt json.RawMessage) ([]json.RawMessage, error) {
	var data Fields
	if json.Unmarshal(receipt, &data) != nil {
		return nil, errors.New("invalid stored receipt")
	}
	items := field[[]json.RawMessage](data, "items")
	if items == nil {
		return nil, errors.New("missing stored receipt items")
	}
	return items, nil
}

// RefundLines mirrors refunds.refund_lines and keeps the original receipt
// fields and selected item order intact in the command passed to RulesGuard.
func RefundLines(payment Payment, indexes []int) (Money, json.RawMessage, error) {
	denial := &GuardViolation{Reason: "receipt"}
	var receipt Fields
	if json.Unmarshal(payment.Receipt, &receipt) != nil || !checkReceiptHeader(receipt) {
		return 0, nil, denial
	}
	items := field[[]json.RawMessage](receipt, "items")
	selected := make([]json.RawMessage, 0, len(indexes))
	parsed := make([]receiptItem, 0, len(indexes))
	seen := make(map[int]bool, len(indexes))
	for _, index := range indexes {
		if index < 0 || index >= len(items) || seen[index] {
			return 0, nil, denial
		}
		seen[index] = true
		item, ok := decodeReceiptItem(items[index])
		if !ok {
			return 0, nil, denial
		}
		selected = append(selected, items[index])
		parsed = append(parsed, item)
	}
	total, ok := checkItems(parsed)
	if !ok {
		return 0, nil, denial
	}
	receipt["items"] = raw(selected)
	return total, raw(receipt), nil
}

func decodeReceiptItem(data json.RawMessage) (receiptItem, bool) {
	var keys Fields
	var item receiptItem
	if json.Unmarshal(data, &keys) != nil || len(keys) != 7 {
		return item, false
	}
	amount := field[Fields](keys, "amount")
	if len(amount) != 2 || amount["value"] == nil || amount["currency"] == nil {
		return item, false
	}
	for _, key := range []string{"description", "quantity", "measure", "vat_code", "payment_subject", "payment_mode"} {
		if keys[key] == nil || isNull(keys[key]) {
			return item, false
		}
	}
	if json.Unmarshal(raw(keys), &item) != nil {
		return item, false
	}
	return item, true
}

// receiptCategories mirrors ClaimTools.load_order's snapshot comparison. An
// entire receipt must match before any estimate code is used for warranty.
func receiptCategories(payment Payment, lines []EstimateLine, catalog Catalog) ([]*string, error) {
	items, err := receiptItems(payment.Receipt)
	if err != nil {
		return nil, err
	}
	categories := make([]*string, len(items))
	if len(lines) == 0 {
		return categories, nil
	}
	rebuilt := make([]receiptItem, 0, len(lines))
	var expected Money
	for _, line := range lines {
		quantity := line.QuantityMilli / 1000
		name, price := line.Name, line.UnitPrice
		if line.QuantityMilli%1000 != 0 {
			volume := fmt.Sprintf("%d,%03d", quantity, line.QuantityMilli%1000)
			suffix := ", " + strings.TrimRight(volume, "0") + " " + line.Unit
			name = strings.TrimRightFunc(truncate(name, max(0, 128-utf8.RuneCountInString(suffix))), unicode.IsSpace) + suffix
			quantity, price = 1, line.Total
		}
		rebuilt = append(rebuilt, receiptItem{
			Description: name, Amount: receiptAmount{Value: price.String(), Currency: "RUB"}, Quantity: quantity,
			Measure: "piece", VATCode: line.VATCode, PaymentSubject: line.PaymentSubject, PaymentMode: "full_payment",
		})
		expected += line.Total
	}
	total, ok := checkItems(rebuilt)
	var receipt Fields
	if !ok || total != expected || json.Unmarshal(payment.Receipt, &receipt) != nil ||
		!checkReceiptHeader(fields(map[string]any{
			"customer": receipt["customer"], "items": rebuilt, "tax_system_code": receipt["tax_system_code"], "internet": true,
		})) {
		return nil, errors.New("invalid reconstructed receipt")
	}
	if len(rebuilt) != len(items) {
		return categories, nil
	}
	for index, rawItem := range items {
		item, ok := decodeReceiptItem(rawItem)
		if !ok || item != rebuilt[index] {
			return categories, nil
		}
	}
	for index, line := range lines {
		if category, exists := catalog.ItemCategories[line.Code]; exists {
			categories[index] = &category
		}
	}
	return categories, nil
}

func (s *Service) preview(ctx context.Context, tx Tx, order Order, payment *Payment, indexes []int) (Money, []string, error) {
	var denial error
	var amount Money
	var receipt json.RawMessage
	if payment == nil || payment.OrderID != order.ID {
		denial = &GuardViolation{Reason: "refund_payment"}
	} else {
		amount, receipt, denial = RefundLines(*payment, indexes)
		if denial == nil {
			denial = s.guard.CheckRefundBalance(ctx, tx, order, *payment, amount, slices.Clone(indexes))
		}
	}
	var violation *GuardViolation
	if denial != nil {
		if errors.As(denial, &violation) {
			if err := audit(tx, order.ID, "refund_preview", false, violation.Reason); err != nil {
				return 0, nil, err
			}
		}
		return 0, nil, denial
	}
	if err := audit(tx, order.ID, "refund_preview", true, "refund_balance_checked"); err != nil {
		return 0, nil, err
	}
	items, err := receiptItems(receipt)
	if err != nil {
		return 0, nil, err
	}
	descriptions := make([]string, 0, len(items))
	for _, item := range items {
		description, _ := decodeReceiptItem(item)
		descriptions = append(descriptions, description.Description)
	}
	return amount, descriptions, nil
}

func (s *Service) refundDetails(amount Money, lines []string) map[string]any {
	return map[string]any{
		"amount": amount.String(), "exceeds_threshold": amount > s.catalog.OwnerRefundThreshold, "lines": lines,
	}
}

func (s *Service) issue(ctx context.Context, orderID int64, consent Approval, payment Payment) (Fields, error) {
	indexes, ok := strictIndexes(consent.Details["line_indexes"])
	if !ok {
		return nil, &GuardViolation{Reason: "receipt"}
	}
	amount, receipt, err := RefundLines(payment, indexes)
	if err != nil {
		return nil, err
	}
	return s.guard.CreateRefund(ctx, RefundCommand{
		OrderID: orderID, ApprovalID: consent.ID, PaymentOpID: payment.ID, Amount: amount, Receipt: receipt,
	})
}
