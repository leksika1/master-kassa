package claims

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"math/big"
	"regexp"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"
)

const (
	claimType       = "client_claim"
	ownerRefundType = "owner_refund"
	refundPurpose   = "refund"
	refundFull      = "refund_full"
	refundPartial   = "refund_partial"
	redo            = "redo_without_refund"
	reject          = "reject"
	review          = "review"
	proposed        = "proposed"
	approved        = "approved"
	rejected        = "rejected"
	pending         = "pending"
	succeeded       = "succeeded"
	canceled        = "canceled"
	reserved        = "reserved"
	unknown         = "unknown"
)

type FlowError string

func (e FlowError) Error() string { return string(e) }

// GuardViolation carries a RulesGuard denial reason across the adapter.
type GuardViolation struct {
	Reason string
}

var guardMessages = map[string]string{
	"not_sent":               "Запрос не был отправлен в ЮKassa. Можно повторить действие.",
	"order":                  "Заказ не найден или уже закрыт.",
	"amount":                 "Сумма отличается от подтверждённой.",
	"receipt":                "Проверьте контакт, позиции и итог чека.",
	"owner":                  "Нужно действующее подтверждение владельца на возврат.",
	"refund_payment":         "Возврат возможен по успешному платежу этого заказа.",
	"refund_balance":         "Сумма превышает доступный остаток для возврата.",
	"refund_lines":           "По одной из выбранных позиций уже проведён или зарезервирован возврат.",
	"refund_read":            "Не удалось проверить историю возвратов.",
	"refund_external_review": "Владелец должен сверить позиции внешнего возврата, прежде чем оформлять новый.",
	"in_flight":              "Запрос уже отправляется. Подождите немного.",
	"unknown":                "ЮKassa не подтвердила результат операции. Нужна сверка с мастером.",
}

func (e *GuardViolation) Error() string {
	if message := guardMessages[e.Reason]; message != "" {
		return message
	}
	return e.Reason
}

type WarrantyRule struct {
	Days              int    `json:"days"`
	Conditions        string `json:"conditions"`
	RefundCalculation string `json:"refund_calculation"`
}

type Catalog struct {
	ItemCategories       map[string]string
	Warranty             map[string]WarrantyRule
	OwnerRefundThreshold Money
}

type lineWarranty struct {
	Category    *string `json:"category"`
	Days        *int    `json:"warranty_days"`
	Start       *string `json:"warranty_start"`
	End         *string `json:"warranty_end"`
	Within      *bool   `json:"within_warranty_window"`
	Description string  `json:"description"`
}

type namedWarranty struct {
	Category string `json:"category"`
	WarrantyRule
}

func isRefund(decision string) bool { return decision == refundFull || decision == refundPartial }

func raw(value any) json.RawMessage {
	encoded, err := json.Marshal(value)
	if err != nil {
		panic(err) // Callers supply typed values or JSON already decoded at a port boundary.
	}
	return encoded
}

func fields(values map[string]any) Fields {
	result := make(Fields, len(values))
	for key, value := range values {
		result[key] = raw(value)
	}
	return result
}

func withFields(base Fields, values map[string]any) Fields {
	result := make(Fields, len(base)+len(values))
	maps.Copy(result, base)
	maps.Copy(result, fields(values))
	return result
}

func field[T any](data Fields, key string) T {
	var value T
	if json.Unmarshal(data[key], &value) != nil {
		var zero T
		return zero
	}
	return value
}

func isNull(data json.RawMessage) bool { return bytes.Equal(bytes.TrimSpace(data), []byte("null")) }

func mustRow[T any](row *T, err error) (*T, error) {
	if err == nil && row == nil {
		err = errors.New("missing related claims record")
	}
	return row, err
}

func recordedApproval(orderID int64, action HumanAction, kind string, amount *Money, at time.Time, data Fields) (Approval, error) {
	if action.Actor <= 0 || action.MessageID <= 0 || action.EventKey == "" || strings.TrimSpace(action.Text) == "" {
		return Approval{}, FlowError("Не удалось записать подтверждение.")
	}
	return Approval{
		OrderID: orderID, Type: kind, Purpose: refundPurpose, Amount: amount,
		HumanAction: action, CreatedAt: at.UTC(), Details: data,
	}, nil
}

func truncate(text string, length int) string {
	if utf8.RuneCountInString(text) <= length {
		return text
	}
	return string([]rune(text)[:length])
}

func isoDateTime(value time.Time) string {
	value = value.UTC().Truncate(time.Microsecond)
	if value.Nanosecond() == 0 {
		return value.Format("2006-01-02T15:04:05+00:00")
	}
	return value.Format("2006-01-02T15:04:05.000000+00:00")
}

const maxAmount Money = 99_999_999_999_999

var decimalPattern = regexp.MustCompile(`^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$`)

func asciiDigits(value string) string {
	return strings.Map(func(r rune) rune {
		if r <= unicode.MaxASCII || !unicode.IsDigit(r) {
			return r
		}
		for _, span := range unicode.Digit.R16 {
			if uint32(r) <= uint32(span.Hi) && uint32(r) >= uint32(span.Lo) {
				return '0' + ((r-rune(span.Lo))/rune(span.Stride))%10
			}
		}
		for _, span := range unicode.Digit.R32 {
			if uint32(r) <= span.Hi && uint32(r) >= span.Lo {
				return '0' + ((r-rune(span.Lo))/rune(span.Stride))%10
			}
		}
		return r
	}, value)
}

func parseDecimal(value string) (Money, error) {
	value = asciiDigits(strings.ReplaceAll(strings.TrimSpace(value), "_", ""))
	if !decimalPattern.MatchString(value) {
		return 0, errors.New("invalid decimal amount")
	}
	number, ok := new(big.Rat).SetString(value)
	if !ok {
		return 0, errors.New("invalid decimal amount")
	}
	number.Mul(number, big.NewRat(100, 1))
	if !number.IsInt() || !number.Num().IsInt64() {
		return 0, errors.New("invalid kopeck amount")
	}
	return Money(number.Num().Int64()), nil
}

func parseAmount(data json.RawMessage) (Money, error) {
	var amount Fields
	if json.Unmarshal(data, &amount) != nil || field[string](amount, "currency") != "RUB" {
		return 0, errors.New("expected RUB amount")
	}
	var text string
	if json.Unmarshal(amount["value"], &text) != nil {
		var integer json.Number
		if json.Unmarshal(amount["value"], &integer) != nil || strings.ContainsAny(string(integer), ".eE") {
			return 0, errors.New("invalid amount")
		}
		text = string(integer)
	}
	kopecks, err := parseDecimal(text)
	if err != nil || kopecks <= 0 || kopecks > maxAmount {
		return 0, errors.New("amount out of range")
	}
	return kopecks, nil
}

func (m Money) String() string {
	if m < 0 {
		return fmt.Sprintf("-%d.%02d", -(m / 100), -(m % 100))
	}
	return fmt.Sprintf("%d.%02d", m/100, m%100)
}

func formatMoney(m Money) string {
	whole, fraction, _ := strings.Cut(m.String(), ".")
	sign := ""
	if digits, negative := strings.CutPrefix(whole, "-"); negative {
		sign, whole = "-", digits
	}
	for index := len(whole) - 3; index > 0; index -= 3 {
		whole = whole[:index] + " " + whole[index:]
	}
	if fraction != "00" {
		whole += "," + fraction
	}
	return sign + whole + " ₽"
}

func audit(tx Tx, orderID int64, tool string, allowed bool, reason string) error {
	return tx.AppendAudit(Audit{OrderID: orderID, Tool: tool, Allowed: allowed, Reason: reason})
}

func notify(tx Tx, orderID, recipient int64, kind, suffix string, data Fields) error {
	if recipient == 0 {
		return nil
	}
	return tx.Enqueue(Notification{
		OrderID: orderID, Recipient: recipient, Kind: kind, Data: data,
		Key: fmt.Sprintf("%d:%s:%s", orderID, kind, suffix),
	})
}
