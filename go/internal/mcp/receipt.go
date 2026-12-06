package mcp

import (
	"encoding/json"
	"regexp"
	"strings"
	"unicode/utf8"

	"github.com/leksika1/master-kassa/go/internal/domain"
	"github.com/shopspring/decimal"
)

var receiptPricePattern = regexp.MustCompile(`^[0-9]+(?:\.[0-9]+)?$`)

// ReceiptMatches checks a receipt from a payment- or refund-filtered request.
// The filter supplies an omitted ID, while an explicit ID must agree with it.
func ReceiptMatches(row Object, paymentID, refundID string, expected decimal.Decimal) bool {
	if _, err := ObjectID(paymentID); err != nil {
		return false
	}
	kind := "payment"
	if refundID != "" {
		kind = "refund"
	}
	if row["type"] != kind || !receiptLink(row, "payment_id", paymentID) || !receiptLink(row, "refund_id", refundID) {
		return false
	}
	if _, err := ObjectID(row["id"]); err != nil {
		return false
	}
	if _, err := RefundStatus(row); err != nil {
		return false
	}
	items, err := Items(row)
	if err != nil || len(items) == 0 {
		return false
	}
	total := decimal.Zero
	for _, item := range items {
		description := Text(item, "description")
		vat, validVAT := domain.Int(item["vat_code"])
		if strings.TrimSpace(description) == "" || utf8.RuneCountInString(description) > 128 ||
			!validVAT || vat < 1 || vat > 12 {
			return false
		}
		switch item["quantity"].(type) {
		case json.Number, int, int64:
		default:
			return false
		}
		quantity, qtyErr := domain.Decimal(item["quantity"])
		amount := Child(item, "amount")
		price, priceErr := domain.ParseAmount(amount)
		if qtyErr != nil || !domain.ValidQuantity(quantity) || priceErr != nil || !receiptPricePattern.MatchString(Text(amount, "value")) {
			return false
		}
		total = total.Add(price.Mul(quantity))
	}
	return total.Equal(expected)
}

func receiptLink(row Object, field, expected string) bool {
	if raw, present := row[field]; present {
		id, err := ObjectID(raw)
		return err == nil && id == expected
	}
	return true
}
