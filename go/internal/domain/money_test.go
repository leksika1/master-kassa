package domain

import (
	"encoding/json"
	"strings"
	"testing"
	"unicode/utf8"

	"github.com/shopspring/decimal"
)

func TestFractionalReceipt(t *testing.T) {
	line := Line{Code: "OIL", Name: strings.Repeat("М", 128), Quantity: decimal.RequireFromString("4.505"), Unit: "л",
		UnitPrice: decimal.NewFromInt(1), Total: Rub(decimal.RequireFromString("4.505")), VATCode: 1, PaymentSubject: "commodity"}
	receipt, err := BuildReceipt([]Line{line}, Contact{Email: "owner@example.invalid"}, 1)
	if err != nil {
		t.Fatal(err)
	}
	item := receipt.Items[0]
	if item.Quantity != 1 || item.Amount.Value != "4.51" || utf8.RuneCountInString(item.Description) != 128 ||
		!strings.HasSuffix(item.Description, ", 4,505 л") || item.Measure != "piece" || item.PaymentMode != "full_payment" {
		t.Fatalf("unexpected receipt item: %+v", item)
	}
}
func TestReceiptQuantityUsesJSONInteger(t *testing.T) {
	for _, raw := range []string{"1.5", "true", `"1"`, "1.0"} {
		var item ReceiptItem
		if err := json.Unmarshal([]byte(`{"quantity":`+raw+`}`), &item); err == nil {
			t.Errorf("accepted quantity %s", raw)
		}
	}
}
func TestParseProviderAmount(t *testing.T) {
	for _, raw := range []any{true, json.Number("1.0"), "0.001", "0", "NaN", "1000000000000.00"} {
		if _, err := ParseAmount(map[string]any{"currency": "RUB", "value": raw}); err == nil {
			t.Errorf("accepted amount %v", raw)
		}
	}
	d, err := ParseAmount(map[string]any{"currency": "RUB", "value": json.Number("10")})
	if err != nil || d.StringFixed(2) != "10.00" {
		t.Fatalf("integer RUB amount: %v %v", d, err)
	}
}
