package ownerqa

import (
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"strings"

	"github.com/shopspring/decimal"
)

type analytics struct {
	store      Store
	businessID int64
	categories map[string]string
}

var orderStatuses = map[string]string{
	"accepted": "Принят", "diagnostics_paid": "Диагностика оплачена",
	"estimate_confirmed": "Смета согласована", "in_progress": "В работе",
	"done": "Работы завершены", "paid": "Оплачен", "closed": "Закрыт",
}

func (a analytics) workOrders(ctx context.Context, p Period, status string) (report, error) {
	rows, err := a.store.WorkOrders(ctx, a.businessID, p, status)
	if err != nil {
		return report{}, err
	}
	counts := make(map[string]int)
	var orders []map[string]any
	var lines []string
	for _, row := range rows {
		counts[row.Status]++
		orders = append(orders, map[string]any{"order_id": row.ID, "status": row.Status})
		lines = append(lines, fmt.Sprintf("№%d · %s", row.ID, fallback(orderStatuses[row.Status], row.Status)))
	}
	return report{
		data: map[string]any{"count": len(rows), "by_status": counts, "orders": firstDetails(orders)},
		text: details(fmt.Sprintf("Заказы, открытые за период %s: %d.", p.Label(), len(rows)), lines),
	}, nil
}

func truthy(value any) bool {
	switch value := value.(type) {
	case nil:
		return false
	case bool:
		return value
	case string:
		return value != ""
	case json.Number:
		n, _ := value.Float64()
		return n != 0
	case int:
		return value != 0
	case int64:
		return value != 0
	case []any:
		return len(value) != 0
	case map[string]any:
		return len(value) != 0
	default:
		return true
	}
}

func fallback(value, other string) string {
	if value == "" {
		return other
	}
	return value
}

func decision(a Approval) string {
	raw := a.Details["classification"]
	if !truthy(raw) {
		raw = a.Details["decision"]
	}
	switch raw {
	case "no", "declined":
		return "declined"
	case nil, "yes", "limit", "approved":
		return "approved"
	case "partial":
		return "partial"
	default:
		return "inconclusive"
	}
}

const draftType = "extra_draft"

type approvalKey struct{ orderID, approvalID int64 }
type responseKey struct {
	approvalKey
	outcome string
}

func extraResponses(rows []Approval, outcome string) (map[approvalKey]Approval, map[responseKey]Approval) {
	evidence := make(map[approvalKey]Approval)
	responses := make(map[responseKey]Approval)
	for _, row := range rows {
		evidence[approvalKey{row.OrderID, row.ID}] = row
		master, hasMaster := integer(row.Details["master_approval_id"])
		result := decision(row)
		if row.Type == draftType || !hasMaster || (result != outcome && result != "partial") {
			continue
		}
		if result == "approved" && (truthy(row.Details["derived_from"]) || truthy(row.Details["retry_of"]) ||
			(row.Details["offer_version"] != nil && !truthy(row.Details["mode"]))) {
			continue
		}
		key := responseKey{approvalKey{row.OrderID, master}, result}
		if _, exists := responses[key]; !exists {
			responses[key] = row
		}
	}
	return evidence, responses
}

func acceptedConsent(linked Approval, evidence map[approvalKey]Approval) (Approval, bool) {
	draftID, ok := integer(linked.Details["draft_id"])
	if !ok {
		return Approval{}, false
	}
	draft := evidence[approvalKey{linked.OrderID, draftID}]
	consentID, ok := integer(draft.Details["accepted_consent_id"])
	if draft.Type != draftType || !ok {
		return Approval{}, false
	}
	consent, ok := evidence[approvalKey{linked.OrderID, consentID}]
	master, matches := integer(consent.Details["master_approval_id"])
	return consent, ok && matches && master == linked.ID
}

func partialSubtraction(line ExtraLine, response Approval) (decimal.Decimal, bool, error) {
	selection, exists := response.Details["selection"]
	if !exists {
		return zero, false, nil
	}
	items, ok := selection.([]any)
	if !ok {
		return zero, false, errInvalidData
	}
	for _, entry := range items {
		item, ok := entry.(map[string]any)
		if !ok || item["line_id"] == nil {
			return zero, false, errInvalidData
		}
		if id, _ := integer(item["line_id"]); id == line.ID {
			value, exists := item["quantity"]
			if !exists {
				return zero, false, errInvalidData
			}
			if value == nil {
				return zero, false, nil
			}
			quantity, err := parseDecimal(value)
			if err != nil {
				return zero, false, err
			}
			return line.UnitPrice.Mul(quantity).Round(2), true, nil
		}
	}
	return zero, false, nil
}

func (a analytics) extraWork(ctx context.Context, p Period, outcome string) (report, error) {
	rows, approvals, err := a.store.ExtraWork(ctx, a.businessID, outcome)
	if err != nil {
		return report{}, err
	}
	evidence, responses := extraResponses(approvals, outcome)
	total := zero
	var selected []map[string]any
	var lines []string
	for _, line := range rows {
		linked := line.Linked
		key := approvalKey{linked.OrderID, linked.ID}
		response, hasResponse := responses[responseKey{key, outcome}]
		if outcome == "approved" {
			if consent, ok := acceptedConsent(linked, evidence); ok {
				response, hasResponse = consent, true
			}
			if !hasResponse {
				response = linked
			}
		} else {
			if !hasResponse {
				response, hasResponse = responses[responseKey{key, "partial"}]
			}
			if !hasResponse && linked.Type == "client_extra" && decision(linked) == outcome {
				response, hasResponse = linked, true
			}
			if !hasResponse {
				continue
			}
		}
		recordedAt := response.CreatedAt
		if hasResponse && decision(response) == "partial" {
			if confirmedAt := providerTime(response.Details["confirmed_at"]); confirmedAt != nil {
				recordedAt = *confirmedAt
			}
		}
		if !p.contains(recordedAt) {
			continue
		}
		name, amount := label(line.Name), line.Total
		if hasResponse && decision(response) == "partial" {
			kept, reduced, err := partialSubtraction(line, response)
			if err != nil {
				return report{}, err
			}
			if reduced {
				amount = amount.Sub(kept)
				if !amount.IsPositive() {
					continue
				}
				name += " (объём сокращён)"
			}
		}
		total = total.Add(amount)
		selected = append(selected, map[string]any{"order_id": linked.OrderID, "name": name, "amount_rub": rubles(amount)})
		lines = append(lines, fmt.Sprintf("Заказ №%d · %s · %s", linked.OrderID, name, money(amount)))
	}
	description := "Отклонённые"
	if outcome == "approved" {
		description = "Согласованные"
	}
	return report{
		data: map[string]any{"count": len(lines), "total_rub": rubles(total), "lines": firstDetails(selected)},
		text: details(fmt.Sprintf("%s допработы за период %s: %d на %s.", description, p.Label(), len(lines), money(total)), lines),
	}, nil
}

var consentTypes = map[string]string{
	"master_estimate": "смета", "client_payment": "оплата", "client_limit": "лимит",
	"client_extra": "допработы", "owner_refund": "возврат",
}

func (a analytics) consents(ctx context.Context, p Period, filter string) (report, error) {
	rows, err := a.store.Consents(ctx, a.businessID, p)
	if err != nil {
		return report{}, err
	}
	counts := make(map[string]int)
	titles := map[string]string{"approved": "согласие", "declined": "отказ"}
	var selected []map[string]any
	var lines []string
	for _, row := range rows {
		outcome := decision(row)
		if titles[outcome] == "" || filter != "" && filter != outcome {
			continue
		}
		counts[outcome]++
		selected = append(selected, map[string]any{"order_id": row.OrderID, "type": row.Type, "outcome": outcome})
		lines = append(lines, fmt.Sprintf("Заказ №%d · %s · %s", row.OrderID,
			fallback(consentTypes[row.Type], row.Type), titles[outcome]))
	}
	return report{
		data: map[string]any{"count": len(lines), "by_outcome": counts, "decisions": firstDetails(selected)},
		text: details(fmt.Sprintf("Решения за период %s: %d. Согласий: %d, отказов: %d.",
			p.Label(), len(lines), counts["approved"], counts["declined"]), lines),
	}, nil
}

var errInvalidData = errors.New("invalid analytics data")

func (a analytics) refundsByReason(ctx context.Context, p Period) (report, error) {
	rows, err := a.store.Refunds(ctx, a.businessID, p)
	if err != nil {
		return report{}, err
	}
	type totals struct {
		count  int
		amount decimal.Decimal
	}
	groups := make(map[string]totals)
	total := zero
	for _, row := range rows {
		reason := row.Approval["reason"]
		if _, claim := integer(row.Approval["claim_id"]); !truthy(reason) && !claim {
			reason = row.Approval["description"]
			if !truthy(reason) {
				reason = row.Result["description"]
			}
		}
		title := fallback(label(textValue(reason)), "Причина не указана")
		group := groups[title]
		group.count++
		group.amount = group.amount.Add(row.Amount)
		groups[title] = group
		total = total.Add(row.Amount)
	}
	var reasons []map[string]any
	var lines []string
	for _, title := range sortedKeys(groups) {
		group := groups[title]
		reasons = append(reasons, map[string]any{"reason": title, "count": group.count, "amount_rub": rubles(group.amount)})
		lines = append(lines, fmt.Sprintf("%s · %d · %s", title, group.count, money(group.amount)))
	}
	return report{
		data: map[string]any{"count": len(rows), "total_rub": rubles(total), "reasons": firstDetails(reasons)},
		text: details(fmt.Sprintf("Завершённые возвраты, созданные за период %s: %d на %s.",
			p.Label(), len(rows), money(total)), lines),
	}, nil
}

type revenueGroup struct {
	masterID int64
	category string
}

func (a analytics) revenue(ctx context.Context, p Period, purpose, groupBy, category string) (report, error) {
	withLines := groupBy == "category" || category != ""
	rows, err := a.store.Revenue(ctx, a.businessID, p, purpose, withLines)
	if err != nil {
		return report{}, err
	}
	var provider, reconciled []RevenueRow
	for _, row := range rows {
		if row.ProviderPaidAt != nil {
			provider = append(provider, row)
		} else {
			reconciled = append(reconciled, row)
		}
	}
	purposeLabels := map[string]string{"diagnostics": " за диагностику", "extra": " за допработы", "final": " за ремонт"}
	scope := purposeLabels[purpose]
	if category != "" {
		scope += " · " + category
	}
	values := make(map[string]any)
	metrics := make(map[string]string)
	var metricOrder []string
	var summaries []string
	for _, bucket := range []struct {
		key, title string
		rows       []RevenueRow
	}{
		{"provider", fmt.Sprintf("Оплаты%s по времени оплаты в ЮKassa за период %s", scope, p.Label()), provider},
		{"reconciliation", fmt.Sprintf("Оплаты%s, подтверждённые при сверке за период %s", scope, p.Label()), reconciled},
	} {
		if len(bucket.rows) == 0 && (len(rows) != 0 || bucket.key == "reconciliation") {
			continue
		}
		data, count, total, groups := a.revenueValues(bucket.rows, groupBy, category)
		values[bucket.key] = data
		totalText := fmt.Sprintf("%s: %s. Число оплат: %d.", bucket.title, money(total), count)
		avgText := "Средний чек недоступен."
		if count > 0 {
			avgText = fmt.Sprintf("Средний чек: %s.", money(average(total, count)))
		}
		summary := details(totalText+" "+avgText, groups)
		metricOrder = append(metricOrder, bucket.key+"_total_and_count", bucket.key+"_average_check")
		metrics[bucket.key+"_total_and_count"] = totalText
		metrics[bucket.key+"_average_check"] = bucket.title + ". " + avgText
		if len(groups) > 0 {
			metricOrder = append(metricOrder, bucket.key+"_breakdown")
			metrics[bucket.key+"_breakdown"] = summary
		}
		summaries = append(summaries, summary)
	}
	text := strings.Join(summaries, "\n")
	metrics["summary"] = text
	return report{data: map[string]any{"by_time": values}, text: text, metrics: metrics, metricOrder: append(metricOrder, "summary")}, nil
}

func (a analytics) revenueValues(rows []RevenueRow, groupBy, category string) (map[string]any, int, decimal.Decimal, []string) {
	groups := make(map[revenueGroup]decimal.Decimal)
	payments := make(map[int64]struct{})
	total := zero
	for _, row := range rows {
		name, amount := "Без категории", row.Amount
		if groupBy == "category" || category != "" {
			if value, exists := a.categories[row.LineCode]; exists {
				name = value
			}
			if category != "" && name != category {
				continue
			}
			if row.LineTotal != nil {
				amount = *row.LineTotal
			}
		}
		switch groupBy {
		case "master":
			key := revenueGroup{masterID: row.MasterID}
			groups[key] = groups[key].Add(amount)
		case "category":
			key := revenueGroup{category: name}
			groups[key] = groups[key].Add(amount)
		}
		payments[row.PaymentOpID] = struct{}{}
		total = total.Add(amount)
	}
	keys := make([]revenueGroup, 0, len(groups))
	for key := range groups {
		keys = append(keys, key)
	}
	slices.SortFunc(keys, func(a, b revenueGroup) int {
		if groupBy == "master" {
			return cmp.Compare(a.masterID, b.masterID)
		}
		return cmp.Compare(a.category, b.category)
	})
	var breakdown []map[string]any
	var lines []string
	for _, key := range keys {
		var group any = key.category
		prefix := ""
		if groupBy == "master" {
			group, prefix = key.masterID, "Мастер "
		}
		amount := groups[key]
		breakdown = append(breakdown, map[string]any{"group": group, "amount_rub": rubles(amount)})
		lines = append(lines, fmt.Sprintf("%s%v · %s", prefix, group, money(amount)))
	}
	count := len(payments)
	var avg any
	if count > 0 {
		avg = rubles(average(total, count))
	}
	return map[string]any{"count": count, "total_rub": rubles(total), "average_check_rub": avg,
		"groups": firstDetails(breakdown)}, count, total, lines
}

func (a analytics) voiceToPaymentLink(ctx context.Context, p Period) (report, error) {
	rows, err := a.store.VoiceSamples(ctx, a.businessID, p)
	if err != nil {
		return report{}, err
	}
	total := zero
	for _, row := range rows {
		secs := decimal.NewFromInt(row.SentAt.Unix() - row.ReceivedAt.Unix())
		fraction := decimal.New(int64(row.SentAt.Nanosecond()-row.ReceivedAt.Nanosecond()), -9)
		total = total.Add(secs).Add(fraction)
	}
	var avg any
	text := "Замеров пока нет."
	if len(rows) != 0 {
		avg = rubles(average(total, len(rows)))
		text = fmt.Sprintf("Среднее время от голоса до ссылки: %s с.", avg)
	}
	return report{
		data: map[string]any{"count": len(rows), "average_seconds": avg},
		text: fmt.Sprintf("Голос → платёжная ссылка за период %s. Замеров: %d. %s", p.Label(), len(rows), text),
	}, nil
}

func (a analytics) unpaidReminders(ctx context.Context, p Period) (report, error) {
	rows, err := a.store.Reminders(ctx, a.businessID, p)
	if err != nil {
		return report{}, err
	}
	reminders, waiting := 0, 0
	for _, row := range rows {
		if row.Kind == "reminder" {
			reminders++
		}
		if row.DeliveredAt == nil {
			waiting++
		}
	}
	alerts := len(rows) - reminders
	return report{
		data: map[string]any{"client_reminders": reminders, "master_alerts": alerts, "waiting": waiting},
		text: fmt.Sprintf("За период %s в очередь поставлено напоминаний клиентам: %d. Уведомлений мастерам: %d. Сейчас в очереди: %d.",
			p.Label(), reminders, alerts, waiting),
	}, nil
}
