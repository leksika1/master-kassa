package ownerqa

import (
	"cmp"
	"context"
	"fmt"
	"slices"
	"strings"
	"time"

	"github.com/shopspring/decimal"
)

type obligationKey struct {
	orderID int64
	purpose string
	master  int64
}

type obligation struct {
	client string
	due    time.Time
	amount decimal.Decimal
	paid   bool
	last   *PaymentAttempt
}

func checkoutState(attempt *PaymentAttempt, at time.Time) (string, *time.Time) {
	if attempt == nil {
		return "not_issued", nil
	}
	data := attempt.Result
	expires := providerTime(data["checkout_expires_at"])
	if expires == nil {
		expires = providerTime(data["expires_at"])
	}
	if data["checkout_expired"] == true || data["status"] == "expired" || expires != nil && !expires.After(at) {
		return "expired", expires
	}
	switch attempt.Status {
	case "canceled":
		return "canceled", expires
	case "unknown", "reserved":
		return "unverified", expires
	}
	if hasCheckoutURL(data) {
		return "active", expires
	}
	return "unavailable", expires
}

func obligations(sources DebtSources) map[obligationKey]obligation {
	rows := make(map[obligationKey]obligation)
	for _, row := range sources.Completed {
		purpose := "final"
		if row.Revision == 0 {
			purpose = "diagnostics"
		}
		rows[obligationKey{orderID: row.OrderID, purpose: purpose}] = obligation{
			client: row.Client, due: row.CompletedAt, amount: row.Amount,
		}
	}
	for _, row := range sources.Extras {
		master, ok := integer(row.Details["master_approval_id"])
		if !ok {
			continue
		}
		key := obligationKey{row.OrderID, "extra", master}
		if _, exists := rows[key]; !exists {
			rows[key] = obligation{client: row.Client, due: row.CreatedAt, amount: row.Amount}
		}
	}
	for i := range sources.Payments {
		row := &sources.Payments[i]
		key := obligationKey{orderID: row.OrderID, purpose: row.Purpose}
		if row.Purpose == "extra" {
			key.master = row.MasterApprovalID
		}
		entry, exists := rows[key]
		if !exists {
			entry = obligation{client: row.Client, due: row.CreatedAt, amount: row.Amount}
		}
		entry.paid = entry.paid || row.Status == "succeeded"
		entry.last = row
		rows[key] = entry
	}
	return rows
}

var purposeTitles = map[string]string{"diagnostics": "Диагностика", "final": "Ремонт", "extra": "Допработы"}
var stateTitles = map[string]string{
	"expired": "срок истёк", "active": "действует", "canceled": "отменена",
	"not_issued": "не выставлена", "unverified": "статус уточняется", "unavailable": "нет ссылки",
}

type unpaidOrder struct {
	orderID int64
	client  string
	total   decimal.Decimal
	links   []string
	items   []map[string]any
}

func (a analytics) unpaid(ctx context.Context, olderThanDays int, at time.Time) (report, error) {
	sources, err := a.store.DebtSources(ctx, a.businessID, at)
	if err != nil {
		return report{}, err
	}
	cutoff := at.UTC().AddDate(0, 0, -olderThanDays)
	rows := obligations(sources)
	var keys []obligationKey
	for key, row := range rows {
		if row.due.Before(cutoff) && !row.paid {
			keys = append(keys, key)
		}
	}
	slices.SortFunc(keys, func(a, b obligationKey) int {
		return cmp.Or(cmp.Compare(a.orderID, b.orderID), cmp.Compare(a.purpose, b.purpose), cmp.Compare(a.master, b.master))
	})

	var orders []unpaidOrder
	total := zero
	for _, key := range keys {
		row := rows[key]
		if purposeTitles[key.purpose] == "" {
			return report{}, errInvalidData
		}
		if len(orders) == 0 || orders[len(orders)-1].orderID != key.orderID {
			orders = append(orders, unpaidOrder{orderID: key.orderID, client: label(row.client)})
		}
		order := &orders[len(orders)-1]
		order.total = order.total.Add(row.amount)
		total = total.Add(row.amount)
		status, expires := checkoutState(row.last, at)
		deadline := ""
		var expiresAt any
		if expires != nil {
			expiresAt = strings.Replace(isoUTC(*expires), "T", " ", 1)
			deadline = fmt.Sprintf(" (до %s МСК)", expires.In(moscow).Format("02.01.2006 15:04"))
		}
		order.items = append(order.items, map[string]any{"purpose": key.purpose, "amount_rub": rubles(row.amount),
			"link_status": status, "link_expires_at": expiresAt})
		order.links = append(order.links, fmt.Sprintf("%s %s, ссылка: %s%s",
			purposeTitles[key.purpose], money(row.amount), stateTitles[status], deadline))
	}

	summary := fmt.Sprintf("Долги старше %d дн.: %d заказов на %s.", olderThanDays, len(orders), money(total))
	var selected []map[string]any
	var lines []string
	for _, row := range orders {
		selected = append(selected, map[string]any{"order_id": row.orderID, "client": row.client,
			"amount_rub": rubles(row.total), "obligations": row.items})
		lines = append(lines, fmt.Sprintf("Заказ №%d · %s · %s. %s", row.orderID, row.client,
			money(row.total), strings.Join(row.links, " / ")))
	}
	text := details(summary, lines)
	return report{
		data: map[string]any{"count": len(orders), "older_than_days": olderThanDays, "total_rub": rubles(total),
			"orders": firstDetails(selected)},
		text:        text,
		metrics:     map[string]string{"total_debt": summary, "debtors_and_link_statuses": text},
		metricOrder: []string{"total_debt", "debtors_and_link_statuses"},
	}, nil
}
