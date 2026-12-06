package ownerqa

import (
	"encoding/json"
	"reflect"
	"strings"
	"testing"
	"time"
)

func TestWorkOrdersAndConsents(t *testing.T) {
	a := service(seedStore(), nil, nil, nil, nil).analytics
	for _, tc := range []struct {
		p      Period
		status string
		count  int
	}{{december, "", 1}, {november, "done", 2}, {december, "closed", 0}} {
		got, err := a.workOrders(t.Context(), tc.p, tc.status)
		check(t, err)
		if got.data["count"] != tc.count {
			t.Fatal(got)
		}
	}
	all, err := a.consents(t.Context(), december, "")
	check(t, err)
	if !reflect.DeepEqual(all.data["by_outcome"], map[string]int{"approved": 1, "declined": 1}) {
		t.Fatal(all)
	}
	declined, err := a.consents(t.Context(), december, "declined")
	check(t, err)
	includes(t, declined.text, "Заказ №1 · допработы · отказ")
}

func TestExtraWorkUsesDecisionDateAndAcceptedVersion(t *testing.T) {
	store := seedStore()
	a := service(store, nil, nil, nil, nil).analytics
	approved, err := a.extraWork(t.Context(), november, "approved")
	check(t, err)
	if approved.data["count"] != 2 || approved.data["total_rub"] != "3456.78" {
		t.Fatal(approved)
	}
	declined, err := a.extraWork(t.Context(), november, "declined")
	check(t, err)
	if declined.data["count"] != 0 {
		t.Fatal(declined)
	}
	for i := range store.extra["approved"] {
		store.extra["approved"][i].Linked.Details = map[string]any{"draft_id": 20}
	}
	store.responses = append(store.responses,
		Approval{ID: 19, OrderID: 1, Type: "client_extra", CreatedAt: at.AddDate(0, -1, 0),
			Details: map[string]any{"classification": "yes", "master_approval_id": 3, "offer_version": 1}},
		Approval{ID: 20, OrderID: 1, Type: "extra_draft", CreatedAt: at.AddDate(0, -1, 0),
			Details: map[string]any{"accepted_consent_id": 21}},
		Approval{ID: 21, OrderID: 1, Type: "client_extra", CreatedAt: at,
			Details: map[string]any{"classification": "yes", "master_approval_id": 3, "offer_version": 2, "mode": "card"}},
	)
	approved, err = a.extraWork(t.Context(), december, "approved")
	check(t, err)
	if approved.data["count"] != 2 {
		t.Fatal(approved)
	}
	approved, err = a.extraWork(t.Context(), november, "approved")
	check(t, err)
	if approved.data["count"] != 0 {
		t.Fatal(approved)
	}
}

func TestPartialDeclineCountsOnlyRemovedQuantity(t *testing.T) {
	store := seedStore()
	store.extra["declined"] = append(store.extra["declined"], ExtraLine{
		ID: 4, Name: " Моторное\tмасло ", UnitPrice: dec("500"), Total: dec("2000"),
		Linked: Approval{ID: 9, OrderID: 1, Type: "master_estimate", CreatedAt: at},
	})
	store.responses = append(store.responses, Approval{ID: 10, OrderID: 1, Type: "client_extra", CreatedAt: at,
		Details: map[string]any{"classification": "partial", "master_approval_id": json.Number("9"),
			"selection": []any{map[string]any{"line_id": json.Number("4"), "quantity": "3"}}}})
	r, err := service(store, nil, nil, nil, nil).analytics.extraWork(t.Context(), december, "declined")
	check(t, err)
	if r.data["count"] != 2 || r.data["total_rub"] != "1400.00" {
		t.Fatal(r)
	}
	includes(t, r.text, "Моторное масло (объём сокращён) · 500,00 ₽")
	store.responses[len(store.responses)-1].Details["confirmed_at"] = "2026-11-30T23:59:00+03:00"
	a := service(store, nil, nil, nil, nil).analytics
	for _, tc := range []struct {
		period Period
		amount string
	}{{november, "500.00"}, {december, "900.00"}} {
		r, err := a.extraWork(t.Context(), tc.period, "declined")
		check(t, err)
		if r.data["total_rub"] != tc.amount {
			t.Fatalf("partial confirmation date put report total in the wrong period: %+v", r.data)
		}
	}
}

func TestRefundsUseClaimReasonAndLegacyFallback(t *testing.T) {
	store := seedStore()
	a := service(store, nil, nil, nil, nil).analytics
	r, err := a.refundsByReason(t.Context(), december)
	check(t, err)
	includes(t, r.text, "Гарантия · 1 · 300,00 ₽")
	r, err = a.refundsByReason(t.Context(), empty)
	check(t, err)
	if r.data["count"] != 0 {
		t.Fatal(r)
	}
	store.refunds = []RefundRow{
		{dec("300"), map[string]any{"claim_id": json.Number("5"), "description": "Возврат по претензии"}, nil},
		{dec("210"), map[string]any{"reason": "Стук", "description": "Условия гарантии"}, nil},
		{dec("150"), map[string]any{"reason": "Течь", "description": "Условия гарантии"}, nil},
	}
	r, err = a.refundsByReason(t.Context(), december)
	check(t, err)
	if r.data["total_rub"] != "660.00" || strings.Contains(r.text, "гарантии") || strings.Contains(r.text, "по претензии") {
		t.Fatal(r)
	}
	for _, line := range []string{"Причина не указана · 1 · 300,00 ₽", "Стук · 1 · 210,00 ₽", "Течь · 1 · 150,00 ₽"} {
		includes(t, r.text, line)
	}
}

func TestRevenueBreakdowns(t *testing.T) {
	a := service(seedStore(), nil, nil, nil, nil).analytics
	for _, tc := range []struct {
		period                               Period
		purpose, group, category, total, avg string
		lines                                []string
		count                                int
	}{
		{november, "extra", "category", "", "3456.78", "3456.78", []string{"labor · 2000,00 ₽", "parts · 1456,78 ₽"}, 1},
		{november, "extra", "master", "parts", "1456.78", "1456.78", []string{"Мастер 44 · 1456,78 ₽"}, 1},
		{december, "diagnostics", "master", "", "3800.00", "1900.00", []string{"Мастер 44 · 1500,00 ₽", "Мастер 45 · 2300,00 ₽"}, 2},
	} {
		r, err := a.revenue(t.Context(), tc.period, tc.purpose, tc.group, tc.category)
		check(t, err)
		values := r.data["by_time"].(map[string]any)["reconciliation"].(map[string]any)
		if values["count"] != tc.count || values["total_rub"] != tc.total || values["average_check_rub"] != tc.avg {
			t.Fatal(r)
		}
		for _, line := range tc.lines {
			includes(t, r.text, line)
		}
	}
	r, err := a.revenue(t.Context(), empty, "", "", "")
	check(t, err)
	if r.data["by_time"].(map[string]any)["provider"].(map[string]any)["average_check_rub"] != nil {
		t.Fatal(r)
	}
	if average(dec("0.01"), 2).StringFixed(2) != "0.01" {
		t.Fatal("average must round half up")
	}
}

func TestVoiceSamplesAndReminders(t *testing.T) {
	a := service(seedStore(), nil, nil, nil, nil).analytics
	voice, err := a.voiceToPaymentLink(t.Context(), december)
	check(t, err)
	if !reflect.DeepEqual(voice.data, map[string]any{"count": 2, "average_seconds": "45.00"}) {
		t.Fatal(voice)
	}
	noVoice, err := a.voiceToPaymentLink(t.Context(), empty)
	check(t, err)
	if noVoice.data["average_seconds"] != nil {
		t.Fatal(voice)
	}
	reminders, err := a.unpaidReminders(t.Context(), december)
	check(t, err)
	if !reflect.DeepEqual(reminders.data, map[string]any{"client_reminders": 1, "master_alerts": 1, "waiting": 1}) {
		t.Fatal(reminders)
	}
}

func TestDebtIsBasedOnCompletionAndPaymentHistory(t *testing.T) {
	store := seedStore()
	a := service(store, nil, nil, nil, nil).analytics
	for threshold, count := range map[int]int{2: 2, 3: 1, 40: 0} {
		r, err := a.unpaid(t.Context(), threshold, at)
		check(t, err)
		if r.data["count"] != count {
			t.Fatal(r)
		}
	}
	original := &store.debts.Payments[0]
	deadline := at.AddDate(0, 0, -1)
	observer := PaymentObservation{Result: original.Result}
	ObservePayment(&observer, "canceled", true, nil, map[string]any{"status": "expired", "expires_at": isoUTC(deadline)})
	original.Status, original.Result = "canceled", observer.Result
	r, err := a.unpaid(t.Context(), 3, at)
	check(t, err)
	includes(t, r.text, "6500,00 ₽, ссылка: срок истёк (до 04.12.2026 16:00 МСК)")
	retry := *original
	retry.CreatedAt, retry.Status = at.Add(-time.Hour), "pending"
	retry.Result = map[string]any{"confirmation_url": "https://example.invalid/fresh"}
	store.debts.Payments = append(store.debts.Payments, retry)
	r, err = a.unpaid(t.Context(), 3, at)
	check(t, err)
	includes(t, r.text, "6500,00 ₽, ссылка: действует")
	if strings.Contains(r.text, "https") {
		t.Fatal(r)
	}
	store.debts.Payments[2].Status = "succeeded"
	r, err = a.unpaid(t.Context(), 3, at)
	check(t, err)
	if r.data["count"] != 0 {
		t.Fatal(r)
	}
	complete := at.AddDate(0, 0, -5)
	store.debts.Completed = []Completion{{1, "Анна", 2, complete, dec("900")}}
	store.debts.Extras = []ExtraCompletion{{
		Approval{OrderID: 1, CreatedAt: complete, Details: map[string]any{"master_approval_id": 77}},
		"Анна", dec("350"),
	}}
	r, err = a.unpaid(t.Context(), 3, at)
	check(t, err)
	if r.data["count"] != 1 || r.data["total_rub"] != "1250.00" {
		t.Fatal(r)
	}
	includes(t, r.text, "Допработы 350,00 ₽, ссылка: не выставлена / Ремонт 900,00 ₽, ссылка: не выставлена")
}

func TestPaidTimeVersusReconciliationInMoscow(t *testing.T) {
	for _, tc := range []struct {
		fields          map[string]any
		hasProviderTime bool
	}{
		{map[string]any{"captured_at": "2026-11-30T23:59:00+03:00", "paid_at": "2026-12-01T00:00:02+03:00"}, true},
		{map[string]any{"captured_at": "invalid", "paid_at": "2026-11-30T20:59:00Z"}, true},
		{map[string]any{"paid_at": "2026-11-30T23:59:00"}, false},
	} {
		observation := PaymentObservation{}
		ObservePayment(&observation, "succeeded", false, tc.fields, nil)
		if (observation.ProviderPaidAt != nil) != tc.hasProviderTime {
			t.Fatal(observation)
		}
		store := seedStore()
		for i := range store.revenue[:2] {
			store.revenue[i].row.ProviderPaidAt = observation.ProviderPaidAt
			store.revenue[i].date = time.Date(2026, 11, 30, 21, 1, 0, 0, time.UTC)
		}
		a := service(store, nil, nil, nil, nil).analytics
		nov, err := a.revenue(t.Context(), november, "extra", "", "")
		check(t, err)
		dec, err := a.revenue(t.Context(), december, "extra", "", "")
		check(t, err)
		if tc.hasProviderTime {
			includes(t, nov.metrics["provider_total_and_count"], "3456,78 ₽")
			includes(t, dec.metrics["provider_total_and_count"], "0,00 ₽")
		} else {
			includes(t, nov.metrics["provider_total_and_count"], "0,00 ₽")
			includes(t, dec.metrics["reconciliation_total_and_count"], "3456,78 ₽")
		}
	}
	store := seedStore()
	store.revenue[2].row.ProviderPaidAt = &store.revenue[2].date
	a := service(store, nil, nil, nil, nil).analytics
	got, err := a.revenue(t.Context(), december, "diagnostics", "", "")
	check(t, err)
	includes(t, got.metrics["provider_average_check"], "Средний чек: 1500,00 ₽.")
	includes(t, got.metrics["reconciliation_average_check"], "Средний чек: 2300,00 ₽.")
	if strings.Contains(got.text, "3800") {
		t.Fatal(got)
	}
}
