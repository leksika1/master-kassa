package ownerqa

import (
	"context"
	"errors"
	"maps"
	"reflect"
	"strings"
	"testing"
)

func TestProviderScopeAndPagination(t *testing.T) {
	for _, tc := range []struct {
		name, status, cursor, id string
		kind                     ProviderKind
	}{
		{"get_payments_list", "succeeded", "next_cursor", "p-diagnostic", ProviderPayment},
		{"get_refunds_list", "succeeded", "next_cursor", "r-good", ProviderRefund},
		{"get_receipts", "canceled", "cursor", "receipt-1", ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var requests []map[string]any
			r := testReader{page: func(name string, f map[string]any) (Page, error) {
				if name != tc.name {
					t.Fatalf("read %s", name)
				}
				requests = append(requests, f)
				owned := map[string]any{"id": tc.id, "status": tc.status, "type": "payment", "payment_id": "p-diagnostic",
					"created_at": "2026-12-04T12:00:00+00:00", "amount": map[string]any{"value": "1500.00", "currency": "RUB"},
					"customer": "PRIVATE_PHONE", "payment_method": "PRIVATE_CARD", "description": "PRIVATE_DESCRIPTION"}
				if f[tc.cursor] == nil {
					// The unrelated item is rejected before any date, status or amount is inspected.
					return Page{Items: []map[string]any{{"id": "foreign", "type": "payment",
						"payment_id": "foreign", "created_at": false}}, NextCursor: "100"}, nil
				}
				wrong := maps.Clone(owned)
				wrong["status"], wrong["id"] = "other", tc.id+"-extra"
				return Page{Items: []map[string]any{owned, owned, wrong}}, nil
			}}
			p := service(seedStore(), r, nil, nil, nil).provider
			var got report
			var err error
			if tc.kind == "" {
				got, err = p.receipts(t.Context(), december, tc.status, "", "")
			} else {
				got, err = p.moneyList(t.Context(), tc.kind, december, tc.status, "")
			}
			check(t, err)
			payload, err := encodePayload(got.data)
			check(t, err)
			if got.data["count"] != 1 || strings.Contains(payload, "PRIVATE") || strings.Contains(got.text, "PRIVATE") {
				t.Fatal(got)
			}
			first := map[string]any{"limit": 100, "status": tc.status,
				"created_at_gte": "2026-11-30T21:00:00+00:00", "created_at_lte": "2026-12-31T20:59:59.999999+00:00"}
			second := maps.Clone(first)
			second[tc.cursor] = "100"
			if !reflect.DeepEqual(requests, []map[string]any{first, second}) {
				t.Fatal(requests)
			}
		})
	}
}

func TestProviderReceiptsByOperation(t *testing.T) {
	p := service(seedStore(), testReader{page: func(string, map[string]any) (Page, error) { return receiptPage(), nil }},
		nil, nil, nil).provider
	for _, tc := range []struct{ payment, refund, count string }{
		{"", "", "problem_count"}, {"p-diagnostic", "", "canceled"}, {"", "r-good", "pending"},
	} {
		r, err := p.receipts(t.Context(), december, "", tc.payment, tc.refund)
		check(t, err)
		want := 1
		if tc.count == "problem_count" {
			want = 2
			includes(t, r.text, "Отменено: 1, в обработке: 1, зарегистрировано: 1.")
		}
		if r.data[tc.count] != want {
			t.Fatal(r)
		}
	}
	for _, filters := range [][2]string{{"p-diagnostic", "r-good"}, {"foreign", ""}, {"", "foreign"}} {
		if _, err := p.receipts(t.Context(), december, "", filters[0], filters[1]); !errors.Is(err, errInvalidData) {
			t.Fatal(err)
		}
	}
}

func TestProviderObjectReadChecksTenantAndIdentity(t *testing.T) {
	for _, tc := range []struct {
		kind ProviderKind
		id   string
	}{
		{ProviderPayment, "p-diagnostic"}, {ProviderInvoice, "invoice-a"}, {ProviderRefund, "r-good"},
	} {
		count := 0
		wrongID := false
		reader := testReader{object: func(kind ProviderKind, id string, order int64) (map[string]any, error) {
			count++
			if kind != tc.kind || id != tc.id || order != 1 {
				t.Fatalf("wrong lookup: %s %q %d", kind, id, order)
			}
			if wrongID {
				id = "another-operation"
			}
			return map[string]any{"id": id, "status": "succeeded", "amount": map[string]any{"value": "1500.00", "currency": "RUB"},
				"description": " Замена\tфильтра ", "payment_method": "PRIVATE_CARD", "customer": "PRIVATE_PHONE"}, nil
		}}
		p := service(seedStore(), reader, nil, nil, nil).provider
		r, err := p.moneyObject(t.Context(), tc.kind, tc.id)
		check(t, err)
		if !reflect.DeepEqual(r.data, map[string]any{
			"id": tc.id, "order_id": int64(1), "status": "succeeded", "amount_rub": "1500.00",
		}) {
			t.Fatal(r)
		}
		_, err = p.moneyObject(t.Context(), tc.kind, "foreign")
		if !errors.Is(err, errInvalidData) || count != 1 {
			t.Fatalf("unscoped object: err=%v reads=%d", err, count)
		}
		wrongID = true
		if _, err = p.moneyObject(t.Context(), tc.kind, tc.id); !errors.Is(err, errInvalidData) {
			t.Fatal(err)
		}
	}
}

func TestRejectMalformedOrExcessivePages(t *testing.T) {
	for name, read := range map[string]readPage{
		"missing items": func(context.Context, map[string]any) (Page, error) { return Page{}, nil },
		"missing id": func(context.Context, map[string]any) (Page, error) {
			return Page{Items: []map[string]any{{"id": true}}}, nil
		},
		"repeated cursor": func(context.Context, map[string]any) (Page, error) {
			return Page{Items: []map[string]any{{"id": "first"}}, NextCursor: "abc"}, nil
		},
		"bad cursor": func(context.Context, map[string]any) (Page, error) {
			return Page{Items: []map[string]any{}, NextCursor: 123}, nil
		},
	} {
		t.Run(name, func(t *testing.T) {
			if _, err := pages(t.Context(), read, "cursor", nil); !errors.Is(err, errInvalidData) {
				t.Fatal(err)
			}
		})
	}
}
