package mcp

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"strings"
	"unicode"
	"unicode/utf8"

	"github.com/leksika1/master-kassa/go/internal/domain"
	"github.com/shopspring/decimal"
)

type Object = map[string]any
type Transport interface {
	Request(context.Context, string, Object) (Object, error)
}

var ErrNotSent = errors.New("MCP session unavailable before tool invocation")
var ErrUnavailable = errors.New("MCP tool unavailable")
var ErrResponse = errors.New("invalid MCP response")
var reads = map[string]bool{"get_payment": true, "get_payments_list": true, "get_invoice": true, "get_refund": true, "get_refunds_list": true, "get_receipts": true}

func IsRead(tool string) bool { return reads[tool] }

var optional = map[string][]string{
	"create_payment": {"metadata", "capture", "confirmation"},
	"create_invoice": {"metadata", "delivery_method", "locale"},
}

type Arguments map[string]map[string]json.RawMessage

func LoadArguments(path string) (Arguments, error) {
	output := Arguments{}
	if path == "" {
		return output, nil
	}
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	var schema struct {
		Tools []struct {
			Name  string
			Input struct{ Properties map[string]json.RawMessage } `json:"inputSchema"`
		}
	}
	if err = json.Unmarshal(data, &schema); err != nil {
		return nil, fmt.Errorf("invalid MCP tools schema: %w", err)
	}
	for _, tool := range schema.Tools {
		output[tool.Name] = tool.Input.Properties
	}
	for name := range optional {
		if output[name] == nil {
			return nil, fmt.Errorf("missing MCP properties for %s", name)
		}
	}
	return output, nil
}

func (a Arguments) Build(tool string, args Object) Object {
	for _, key := range optional[tool] {
		if _, ok := a[tool][key]; !ok {
			delete(args, key)
		}
	}
	return args
}

func Reference(key string) string { return " [MK:" + key + "]" }
func Matches(data Object, key string) bool {
	if metadata, ok := data["metadata"].(map[string]any); ok {
		if value, exists := metadata["operation_key"]; exists {
			return value == key
		}
	}
	return strings.HasSuffix(Text(data, "description"), Reference(key))
}
func Text(data Object, key string) string  { v, _ := data[key].(string); return v }
func Child(data Object, key string) Object { v, _ := data[key].(map[string]any); return v }

func ObjectID(v any) (string, error) {
	id, ok := v.(string)
	if !ok || id == "" || utf8.RuneCountInString(id) > 128 || strings.ContainsFunc(id, unicode.IsSpace) {
		return "", ErrResponse
	}
	return id, nil
}
func MoneyObject(data Object) error {
	_, err := ObjectID(data["id"])
	_, status := data["status"].(string)
	if err != nil || !status || Child(data, "amount") == nil {
		return ErrResponse
	}
	return nil
}
func InvoicePaymentID(data Object) (string, error) {
	if data["payment_details"] == nil {
		return "", nil
	}
	details := Child(data, "payment_details")
	if details == nil {
		return "", ErrResponse
	}
	if id, ok := details["id"]; ok {
		return ObjectID(id)
	}
	return "", nil
}
func Items(data Object) ([]Object, error) {
	raw, ok := data["items"].([]any)
	if !ok {
		return nil, ErrResponse
	}
	if _, ok := data["next_cursor"].(string); !ok && data["next_cursor"] != nil {
		return nil, ErrResponse
	}
	rows := make([]Object, 0, len(raw))
	for _, value := range raw {
		row, ok := value.(map[string]any)
		if !ok || row == nil {
			return nil, ErrResponse
		}
		rows = append(rows, row)
	}
	return rows, nil
}
func PaymentStatus(data Object) (string, error) {
	switch status := Text(data, "status"); status {
	case domain.Succeeded, domain.Canceled:
		return status, nil
	case domain.Pending, "waiting_for_capture":
		return domain.Pending, nil
	default:
		return "", ErrResponse
	}
}

func InvoiceStatus(data Object) (string, error) {
	switch Text(data, "status") {
	case "paid", "succeeded":
		return domain.Succeeded, nil
	case "expired", "canceled":
		return domain.Canceled, nil
	case "pending":
		return domain.Pending, nil
	default:
		return "", ErrResponse
	}
}
func RefundStatus(data Object) (string, error) {
	switch status := Text(data, "status"); status {
	case domain.Pending, domain.Succeeded, domain.Canceled:
		return status, nil
	default:
		return "", ErrResponse
	}
}
func RefundObject(data Object) error {
	if MoneyObject(data) != nil {
		return ErrResponse
	}
	if _, err := ObjectID(data["payment_id"]); err != nil {
		return err
	}
	if _, err := RefundStatus(data); err != nil {
		return err
	}
	if _, err := domain.ParseAmount(data["amount"]); err != nil {
		return ErrResponse
	}
	return nil
}

func ValidateRead(tool string, data Object) error {
	switch tool {
	case "get_payment", "get_invoice":
		if err := MoneyObject(data); err != nil {
			return err
		}
		if tool == "get_invoice" {
			_, err := InvoicePaymentID(data)
			return err
		}
	case "get_refund":
		return RefundObject(data)
	case "get_payments_list", "get_receipts", "get_refunds_list":
		rows, err := Items(data)
		if err != nil {
			return err
		}
		if tool == "get_refunds_list" {
			if data["next_cursor"] == "" {
				return ErrResponse
			}
			for _, row := range rows {
				if err := RefundObject(row); err != nil {
					return err
				}
			}
		}
	}
	return nil
}

func CheckoutURL(data Object) string {
	url := Text(data, "url")
	if url == "" {
		url = Text(data, "confirmation_url")
	}
	if url == "" {
		url = Text(Child(data, "confirmation"), "confirmation_url")
	}
	if strings.HasPrefix(url, "https://") && !strings.ContainsFunc(url, unicode.IsSpace) {
		return url
	}
	return ""
}

func WriteResult(tool string, raw Object, expected decimal.Decimal, mode string) (Object, error) {
	id, err := ObjectID(raw["id"])
	amount, amountErr := domain.ParseAmount(raw["amount"])
	if err != nil || amountErr != nil || !amount.Equal(expected) {
		return nil, ErrResponse
	}
	var status string
	switch tool {
	case "create_payment":
		status, err = PaymentStatus(raw)
	case "create_invoice":
		status, err = InvoiceStatus(raw)
	case "create_refund":
		status, err = RefundStatus(raw)
	default:
		return nil, ErrResponse
	}
	if err != nil {
		return nil, err
	}
	url := CheckoutURL(raw)
	if status == domain.Pending && (mode == "invoice" || mode == "link") && url == "" {
		return nil, ErrResponse
	}
	result := Object{"id": id, "status": raw["status"], "amount": domain.AmountOf(expected)}
	if url != "" {
		if tool == "create_invoice" {
			result["url"] = url
		} else {
			result["confirmation_url"] = url
		}
	}
	if tool == "create_refund" {
		payment, err := ObjectID(raw["payment_id"])
		if err != nil {
			return nil, err
		}
		result["payment_id"] = payment
	}
	return result, nil
}
