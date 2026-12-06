package rules_test

import (
	"context"
	"sync"
	"testing"
	"time"

	"github.com/leksika1/master-kassa/go/internal/db"
	"github.com/leksika1/master-kassa/go/internal/domain"
	"github.com/leksika1/master-kassa/go/internal/mcp"
	"github.com/leksika1/master-kassa/go/internal/rules"
	"github.com/shopspring/decimal"
)

func TestBaseEstimateRejectsCumulativeQuantity(t *testing.T) {
	request := domain.Request{Code: "OIL_CHANGE", Quantity: decimal.NewFromInt(1)}
	t.Run("manual", func(t *testing.T) {
		f := setup(t)
		f.settleDiagnostics(t)
		draft, err := f.orders.Propose(t.Context(), f.charge.OrderID, master, []domain.Request{request, request}, nil, nil, nil)
		if err == nil {
			t.Fatalf("over-limit draft was saved: %+v", draft.Lines)
		}
	})
	t.Run("saved draft", func(t *testing.T) {
		f := setup(t)
		f.settleDiagnostics(t)
		ctx := t.Context()
		order := f.charge.OrderID
		draft, err := f.orders.Propose(ctx, order, master, []domain.Request{request}, nil, nil, nil)
		checked(t, err)
		checked(t, db.InsertLine(ctx, f.store, order, draft.Revision, draft.Lines[0]))
		if err = f.orders.Confirm(ctx, order, draft.Revision, action(master, 11)); err == nil {
			t.Fatal("confirmed an over-limit saved draft")
		}
		state, err := f.orders.MasterOrder(ctx, order, master)
		checked(t, err)
		if state.Status != domain.DiagnosticsPaid {
			t.Fatalf("order advanced to %s", state.Status)
		}
	})
}

func TestRefundInFlightCountsOnlyOnce(t *testing.T) {
	f := setup(t)
	f.settleDiagnostics(t)
	ctx := t.Context()
	order := f.charge.OrderID
	for code, amount := range map[string]int64{"FILTER_OIL": 600, "OIL_CHANGE": 400} {
		item := f.orders.Catalog.ByCode[code]
		item.Price.Decimal = decimal.NewFromInt(amount)
		f.orders.Catalog.ByCode[code] = item
	}
	draft, err := f.orders.Propose(ctx, order, master, []domain.Request{
		{Code: "FILTER_OIL", Quantity: decimal.NewFromInt(1)}, {Code: "OIL_CHANGE", Quantity: decimal.NewFromInt(1)},
	}, nil, nil, nil)
	checked(t, err)
	checked(t, f.orders.Confirm(ctx, order, draft.Revision, action(master, 10)))
	checked(t, f.orders.Begin(ctx, order, master))
	_, err = f.billing.FinishWork(ctx, order, action(master, 11))
	checked(t, err)
	issued, err := f.billing.ChooseCheckout(ctx, order, action(client, 12), domain.Final, "invoice", "", nil)
	checked(t, err)
	id, err := f.fake.Pay(mcp.Text(issued, "id"), false)
	checked(t, err)
	f.poller.Tick(ctx)
	payment, err := db.One(f.store.QueryRow(ctx, "select "+db.PaymentColumns+" from payment_ops where payment_id=$1", id), db.ScanPayment)
	checked(t, err)
	if payment == nil || payment.Status != domain.Succeeded {
		t.Fatal("missing settled payment")
	}

	published := make(chan struct{})
	release := make(chan struct{})
	var unblock sync.Once
	firstDone := make(chan struct{})
	var firstErr error
	defer func() { unblock.Do(func() { close(release) }); <-firstDone }()
	guard := rules.New(f.store, transportFunc(func(ctx context.Context, tool string, args mcp.Object) (mcp.Object, error) {
		result, err := f.fake.Request(ctx, tool, args)
		if tool == "create_refund" && err == nil && args["amount"] != nil {
			amount, err := domain.ParseAmount(args["amount"])
			if err == nil && amount.Equal(decimal.NewFromInt(600)) {
				close(published)
				select {
				case <-release:
				case <-ctx.Done():
					return nil, ctx.Err()
				}
			}
		}
		return result, err
	}), "https://t.me/", nil)
	first := f.refund(t, payment, owner, 20, []int{0})
	go func() { defer close(firstDone); _, firstErr = guard.CreateRefund(ctx, first) }()
	select {
	case <-published:
	case <-time.After(5 * time.Second):
		t.Fatal("first refund did not reach the provider")
	}
	_, err = guard.CreateRefund(ctx, f.refund(t, payment, owner, 21, []int{0}))
	if err == nil {
		t.Fatal("reserved line was refunded again")
	}
	_, err = guard.CreateRefund(ctx, f.refund(t, payment, owner, 22, []int{1}))
	if err != nil {
		t.Fatalf("unrelated 400 RUB line was rejected: %v", err)
	}
	unblock.Do(func() { close(release) })
	<-firstDone
	checked(t, firstErr)
	if f.fake.Calls("create_refund") != 2 {
		t.Fatal("expected exactly two provider refunds")
	}
}
