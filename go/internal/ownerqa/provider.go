package ownerqa

import (
	"context"
	"encoding/json"
	"fmt"
	"maps"
	"strconv"
	"strings"
	"time"

	"github.com/shopspring/decimal"
)

const pageLimit = 100
const maxPages = 100

var providerStatuses = map[string]string{
	"pending": "ожидает", "waiting_for_capture": "ожидает подтверждения", "succeeded": "успешно",
	"canceled": "отменён", "paid": "оплачен", "unpaid": "не оплачен", "expired": "истёк",
}

type provider struct {
	store      Store
	businessID int64
	reader     MCPReader
}

type readPage func(context.Context, map[string]any) (Page, error)

func pages(ctx context.Context, read readPage, cursorKey string, filters map[string]any) ([]map[string]any, error) {
	var items []map[string]any
	ids := make(map[string]bool)
	cursors := make(map[string]bool)
	cursor := ""
	for range maxPages {
		args := make(map[string]any, len(filters)+2)
		maps.Copy(args, filters)
		args["limit"] = pageLimit
		if cursor != "" {
			args[cursorKey] = cursor
		}
		page, err := read(ctx, args)
		if err != nil {
			return nil, fmt.Errorf("%w: provider list unavailable", errInvalidData)
		}
		if page.Items == nil {
			return nil, fmt.Errorf("%w: missing list items", errInvalidData)
		}
		for _, item := range page.Items {
			id := textValue(item["id"])
			if id == "" {
				return nil, fmt.Errorf("%w: invalid list item", errInvalidData)
			}
			if !ids[id] {
				items = append(items, item)
				ids[id] = true
			}
		}
		if page.NextCursor == nil {
			return items, nil
		}
		next, ok := page.NextCursor.(string)
		if !ok || cursors[next] {
			return nil, fmt.Errorf("%w: invalid or repeated cursor", errInvalidData)
		}
		if next == "" {
			return items, nil
		}
		cursors[next], cursor = true, next
	}
	return nil, fmt.Errorf("%w: too many result pages", errInvalidData)
}

func providerDateFilters(p Period, filters map[string]string) map[string]any {
	start, end := p.Bounds()
	result := map[string]any{
		"created_at_gte": isoUTC(start), "created_at_lte": isoUTC(end.Add(-time.Microsecond)),
	}
	for k, v := range filters {
		result[k] = v
	}
	return result
}

func providerMatches(row map[string]any, p Period, filters map[string]string) (bool, error) {
	if raw, exists := row["created_at"]; exists {
		t, ok := parseISO(textValue(raw), false)
		if !ok {
			return false, errInvalidData
		}
		if !p.contains(t) {
			return false, nil
		}
	}
	for k, v := range filters {
		if textValue(row[k]) != v {
			return false, nil
		}
	}
	return true, nil
}

func parseDecimal(value any) (decimal.Decimal, error) {
	var text string
	if s, ok := value.(string); ok {
		text = strings.ReplaceAll(strings.TrimFunc(s, pythonSpace), "_", "")
	} else if n, ok := value.(json.Number); ok {
		text = string(n)
	} else if n, ok := integer(value); ok {
		text = strconv.FormatInt(n, 10)
	} else if n, ok := value.(decimal.Decimal); ok {
		return n, nil
	} else {
		return zero, errInvalidData
	}
	d, err := decimal.NewFromString(text)
	if err != nil {
		return zero, errInvalidData
	}
	return d, nil
}

func providerAmount(raw any) (decimal.Decimal, error) {
	value, ok := raw.(map[string]any)
	if !ok || textValue(value["currency"]) != "RUB" {
		return zero, errInvalidData
	}
	if n, ok := value["value"].(json.Number); ok && strings.ContainsAny(string(n), ".eE") {
		return zero, errInvalidData // Python parse_amount rejects JSON floats.
	}
	d, err := parseDecimal(value["value"])
	if err != nil || !d.IsPositive() {
		return zero, errInvalidData
	}
	// Check scale and magnitude without rescaling an untrusted provider exponent.
	digits := d.Coefficient().String()
	exp := int64(d.Exponent())
	trailing := len(digits) - len(strings.TrimRight(digits, "0"))
	if int64(len(digits))+exp > 12 || exp+int64(trailing) < -2 {
		return zero, errInvalidData
	}
	return d, nil
}

// decimalString preserves the provider Decimal's input scale in the LLM payload.
func decimalString(d decimal.Decimal) string {
	exp := int(d.Exponent())
	digits := d.Coefficient().String()
	if exp > 0 {
		first := digits[:1]
		if len(digits) > 1 {
			first += "." + digits[1:]
		}
		return first + "E+" + strconv.Itoa(exp+len(digits)-1)
	}
	return d.StringFixed(-int32(exp))
}

type moneyItem struct {
	id, status, createdAt, description string
	hasCreatedAt                       bool
	orderID                            int64
	amount                             decimal.Decimal
}

func readMoney(row map[string]any, orderID int64) (moneyItem, error) {
	status := textValue(row["status"])
	if providerStatuses[status] == "" {
		return moneyItem{}, errInvalidData
	}
	amount, err := providerAmount(row["amount"])
	if err != nil {
		return moneyItem{}, err
	}
	created, hasCreated := row["created_at"].(string)
	return moneyItem{
		id: textValue(row["id"]), orderID: orderID, status: status, amount: amount,
		createdAt: created, hasCreatedAt: hasCreated, description: label(textValue(row["description"])),
	}, nil
}

func (r moneyItem) data() map[string]any {
	item := map[string]any{"id": r.id, "order_id": r.orderID, "status": r.status, "amount_rub": decimalString(r.amount)}
	if r.hasCreatedAt {
		item["created_at"] = r.createdAt
	}
	if r.description != "" {
		item["description"] = r.description
	}
	return item
}

func (r moneyItem) text() string {
	line := fmt.Sprintf("Заказ №%d · %s · %s", r.orderID, providerStatuses[r.status], money(r.amount))
	if r.description != "" {
		line += " · " + r.description
	}
	return line
}

func (p provider) moneyObject(ctx context.Context, kind ProviderKind, id string) (report, error) {
	ids, err := p.store.ProviderOrders(ctx, p.businessID, kind, id)
	if err != nil {
		return report{}, err
	}
	orderID, ok := ids[id]
	if !ok || p.reader == nil {
		return report{}, errInvalidData
	}
	title, read := "Платёж", p.reader.GetPayment
	switch kind {
	case ProviderInvoice:
		title, read = "Счёт", p.reader.GetInvoice
	case ProviderRefund:
		title, read = "Возврат", p.reader.GetRefund
	}
	row, err := read(ctx, id, orderID)
	if err != nil {
		return report{}, fmt.Errorf("%w: provider object unavailable", errInvalidData)
	}
	if textValue(row["id"]) != id {
		return report{}, errInvalidData
	}
	item, err := readMoney(row, orderID)
	if err != nil {
		return report{}, err
	}
	return report{data: item.data(), text: title + " ЮKassa. " + item.text()}, nil
}

func (p provider) moneyList(ctx context.Context, kind ProviderKind, period Period, status, paymentID string) (report, error) {
	if p.reader == nil {
		return report{}, errInvalidData
	}
	ids, err := p.store.ProviderOrders(ctx, p.businessID, kind, "")
	if err != nil {
		return report{}, err
	}
	title, read := "Платежи", p.reader.GetPaymentsList
	if kind == ProviderRefund {
		title, read = "Возвраты", p.reader.GetRefundsList
	}
	filters := make(map[string]string)
	if status != "" {
		filters["status"] = status
	}
	if paymentID != "" {
		payments, err := p.store.ProviderOrders(ctx, p.businessID, ProviderPayment, paymentID)
		if err != nil {
			return report{}, err
		}
		if _, exists := payments[paymentID]; !exists {
			return report{}, errInvalidData
		}
		filters["payment_id"] = paymentID
	}
	var rows []map[string]any
	if len(ids) > 0 {
		rows, err = pages(ctx, read, "next_cursor", providerDateFilters(period, filters))
		if err != nil {
			return report{}, err
		}
	}
	counts := make(map[string]int)
	total := zero
	var found []map[string]any
	var lines []string
	for _, row := range rows {
		orderID, exists := ids[textValue(row["id"])]
		if !exists {
			continue
		}
		match, err := providerMatches(row, period, filters)
		if err != nil {
			return report{}, err
		}
		if !match {
			continue
		}
		item, err := readMoney(row, orderID)
		if err != nil {
			return report{}, err
		}
		found = append(found, item.data())
		lines = append(lines, item.text())
		counts[item.status]++
		total = total.Add(item.amount)
	}
	summary := fmt.Sprintf("%s ЮKassa за период %s: %d на %s.", title, period.Label(), len(found), money(total))
	var breakdown []string
	for _, key := range sortedKeys(counts) {
		breakdown = append(breakdown, fmt.Sprintf("%s — %d", providerStatuses[key], counts[key]))
	}
	if len(breakdown) > 0 {
		summary += " Статусы: " + strings.Join(breakdown, ", ") + "."
	}
	return report{
		data: map[string]any{"count": len(found), "total_rub": decimalString(total), "by_status": counts,
			"items": firstDetails(found)},
		text: details(summary, lines),
	}, nil
}

func (p provider) receipts(ctx context.Context, period Period, status, paymentID, refundID string) (report, error) {
	if p.reader == nil || paymentID != "" && refundID != "" {
		return report{}, errInvalidData
	}
	payments, err := p.store.ProviderOrders(ctx, p.businessID, ProviderPayment, paymentID)
	if err != nil {
		return report{}, err
	}
	refunds, err := p.store.ProviderOrders(ctx, p.businessID, ProviderRefund, refundID)
	if err != nil {
		return report{}, err
	}
	if paymentID != "" && len(payments) == 0 || refundID != "" && len(refunds) == 0 {
		return report{}, errInvalidData
	}
	filters := make(map[string]string)
	for k, v := range map[string]string{"status": status, "payment_id": paymentID, "refund_id": refundID} {
		if v != "" {
			filters[k] = v
		}
	}
	var rows []map[string]any
	if len(payments) > 0 || len(refunds) > 0 {
		rows, err = pages(ctx, p.reader.GetReceipts, "cursor", providerDateFilters(period, filters))
		if err != nil {
			return report{}, err
		}
	}
	counts := make(map[string]int)
	var found []map[string]any
	for _, row := range rows {
		kind := textValue(row["type"])
		var orderID int64
		var exists bool
		switch kind {
		case "payment":
			orderID, exists = payments[textValue(row["payment_id"])]
		case "refund":
			orderID, exists = refunds[textValue(row["refund_id"])]
		}
		if !exists {
			continue
		}
		match, err := providerMatches(row, period, filters)
		if err != nil {
			return report{}, err
		}
		if !match {
			continue
		}
		status := textValue(row["status"])
		if providerStatuses[status] == "" {
			return report{}, errInvalidData
		}
		counts[status]++
		found = append(found, map[string]any{"order_id": orderID, "type": kind, "status": status})
	}
	canceled, pending, succeeded := counts["canceled"], counts["pending"], counts["succeeded"]
	problems := canceled + pending
	scope := ""
	if status != "" {
		scope = " · статус «" + providerStatuses[status] + "»"
	}
	return report{
		data: map[string]any{"count": len(found), "canceled": canceled, "pending": pending, "succeeded": succeeded,
			"problem_count": problems, "receipts": firstDetails(found)},
		text: fmt.Sprintf("Чеки ЮKassa за период %s%s. Не зарегистрированы или в обработке: %d. "+
			"Отменено: %d, в обработке: %d, зарегистрировано: %d.", period.Label(), scope, problems, canceled, pending, succeeded),
	}, nil
}
