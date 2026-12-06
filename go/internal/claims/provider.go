package claims

import (
	"encoding/json"
	"errors"
	"strings"
	"unicode"
	"unicode/utf8"
)

var errProvider = errors.New("invalid provider response")

func validProviderID(id string) bool {
	return id != "" && utf8.RuneCountInString(id) <= 128 && strings.IndexFunc(id, unicode.IsSpace) < 0
}

func paymentStatus(status string) string {
	switch status {
	case "succeeded", "paid":
		return succeeded
	case "canceled", "expired":
		return canceled
	case "pending", "waiting_for_capture":
		return pending
	default:
		return ""
	}
}

func refundStatus(status string) bool {
	return status == succeeded || status == pending || status == canceled
}

func validateRefund(row Fields) (Money, error) {
	amount, err := parseAmount(row["amount"])
	if err != nil || !refundStatus(field[string](row, "status")) ||
		!validProviderID(field[string](row, "id")) || !validProviderID(field[string](row, "payment_id")) {
		return 0, errProvider
	}
	return amount, nil
}

func providerPage(data Fields, refunds bool) ([]Fields, *string, error) {
	var items []Fields
	if json.Unmarshal(data["items"], &items) != nil || items == nil {
		return nil, nil, errProvider
	}
	var cursor *string
	if next, exists := data["next_cursor"]; exists && json.Unmarshal(next, &cursor) != nil {
		return nil, nil, errProvider
	}
	if refunds && cursor != nil && *cursor == "" {
		return nil, nil, errProvider
	}
	for _, item := range items {
		if item == nil {
			return nil, nil, errProvider
		}
		if refunds {
			if _, err := validateRefund(item); err != nil {
				return nil, nil, err
			}
		}
	}
	return items, cursor, nil
}
