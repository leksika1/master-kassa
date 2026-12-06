package rules_test

import (
	"context"
	"testing"

	"github.com/leksika1/master-kassa/go/internal/db"
	"github.com/leksika1/master-kassa/go/internal/domain"
	"github.com/leksika1/master-kassa/go/internal/mcp"
	"github.com/leksika1/master-kassa/go/internal/rules"
	"github.com/shopspring/decimal"
)

func (f *fixture) settleDiagnostics(t *testing.T) *db.Operation {
	t.Helper()
	result, err := f.guard.CreatePayment(t.Context(), f.charge)
	checked(t, err)
	_, err = f.fake.Pay(mcp.Text(result, "id"), true)
	checked(t, err)
	f.poller.Tick(t.Context())
	op, err := db.ByApproval(t.Context(), f.store, f.charge.OrderID, domain.Diagnostics, f.charge.ApprovalID)
	checked(t, err)
	if op.Status != domain.Succeeded || op.ReceiptStatus != domain.Succeeded {
		t.Fatalf("operation not reconciled: %s/%s", op.Status, op.ReceiptStatus)
	}
	return op
}

func (f *fixture) extra(t *testing.T, seq int64, code string, limitBacked bool) rules.Charge {
	t.Helper()
	ctx := t.Context()
	lines, err := f.orders.Catalog.Estimate([]domain.Request{{Code: code, Quantity: decimal.NewFromInt(1)}})
	checked(t, err)
	amount := domain.Total(lines)
	order, err := f.orders.MasterOrder(ctx, f.charge.OrderID, master)
	checked(t, err)
	masterApproval := f.approve(t, order.ID, master, seq, domain.MasterEstimate, domain.Extra, amount, nil)
	checked(t, db.InsertLine(ctx, f.store, order.ID, int(seq), lines[0]))
	_, err = f.store.Exec(ctx, "update estimate_lines set kind='extra',status='done',approval_id=$3 where work_order_id=$1 and revision=$2", order.ID, seq, masterApproval)
	checked(t, err)
	method, err := db.GetMethod(ctx, f.store, order.ClientID)
	checked(t, err)
	limit, err := db.GetLimit(ctx, f.store, order.ID)
	checked(t, err)
	structure := db.Object{"mode": "card", "master_approval_id": masterApproval, "payment_method_id": method.ID}
	kind := domain.ClientExtra
	if limitBacked {
		kind = domain.ClientLimit
		structure["limit_consent_id"] = limit.ConsentID
	}
	consent := f.approve(t, order.ID, client, seq+1, kind, domain.Extra, amount, structure)
	receipt, err := domain.BuildReceipt(lines, f.charge.Receipt.Customer, order.Tax)
	checked(t, err)
	return rules.Charge{OrderID: order.ID, ApprovalID: consent, MasterID: masterApproval, Purpose: domain.Extra, Mode: "card", Amount: amount, Receipt: receipt}
}

func TestLimitExactBoundaryAndExplicitConsent(t *testing.T) {
	f := setup(t)
	f.settleDiagnostics(t)
	ctx := t.Context()
	checked(t, f.billing.SetLimit(ctx, f.charge.OrderID, action(client, 3), decimal.NewFromInt(2000), false, 0, nil))
	for i, code := range []string{"FILTER_AIR", "PLUG"} {
		charge := f.extra(t, int64(10+i*10), code, true)
		result, err := f.guard.CreatePayment(ctx, charge)
		checked(t, err)
		if result["status"] != domain.Succeeded {
			t.Fatalf("card payment: %v", result)
		}
	}
	blocked := f.extra(t, 30, "WHEEL_BALANCE", true)
	_, err := f.guard.CreatePayment(ctx, blocked)
	expectDenial(t, err, "limit")
	_, err = f.guard.CreatePayment(ctx, f.extra(t, 40, "WHEEL_BALANCE", false))
	checked(t, err)
	f.audit(t, "create_payment", "limit", f.charge.OrderID, false)
}
func TestUnlimitedStillNeedsCurrentConsent(t *testing.T) {
	f := setup(t)
	f.settleDiagnostics(t)
	ctx := t.Context()
	checked(t, f.billing.SetLimit(ctx, f.charge.OrderID, action(client, 3), decimal.Zero, true, 0, nil))
	_, err := f.guard.CreatePayment(ctx, f.extra(t, 10, "TIMING_WORK", true))
	checked(t, err)
	_, err = f.store.Exec(ctx, "update approvals set valid_until=now()-interval '1 second' where id=(select consent_id from client_limits where work_order_id=$1)", f.charge.OrderID)
	checked(t, err)
	_, err = f.guard.CreatePayment(ctx, f.extra(t, 20, "PLUG", true))
	expectDenial(t, err, "limit")
}

func TestExtraLinkRetainsLimitReservation(t *testing.T) {
	f := setup(t)
	f.settleDiagnostics(t)
	ctx := t.Context()
	order := f.charge.OrderID
	checked(t, f.billing.SetLimit(ctx, order, action(client, 3), decimal.NewFromInt(2000), false, 0, nil))
	charge := f.extra(t, 10, "FILTER_AIR", true)
	limit, err := db.GetLimit(ctx, f.store, order)
	checked(t, err)
	_, err = f.store.Exec(ctx, "update approvals set event_key='extra-limit:42' where id=$1", charge.ApprovalID)
	checked(t, err)
	_, err = f.store.Exec(ctx, "update approvals set details=$2 where id=$1", charge.MasterID, db.Object{"draft_id": 42})
	checked(t, err)
	charge.Mode = "link"
	charge.ApprovalID = f.approve(t, order, client, 20, domain.ClientExtra, domain.Extra, charge.Amount,
		db.Object{"master_approval_id": charge.MasterID, "mode": "link"})
	result, err := f.guard.CreatePayment(ctx, charge)
	checked(t, err)
	stored, err := db.ByApproval(ctx, f.store, order, domain.Extra, charge.ApprovalID)
	checked(t, err)
	args, err := f.fake.Request(ctx, "get_payment", mcp.Object{"id": result["id"]})
	checked(t, err)
	if stored.LimitID == nil || *stored.LimitID != limit.ConsentID || args["save_payment_method"] != "optional" {
		t.Fatal("extra link lost the original limit reservation or card opt-in")
	}
}

func (f *fixture) refund(t *testing.T, op *db.Operation, actor, number int64, indexes []int) rules.Refund {
	t.Helper()
	r := op.Receipt
	r.Items = nil
	amount := decimal.Zero
	for _, index := range indexes {
		item := op.Receipt.Items[index]
		r.Items = append(r.Items, item)
		price, err := domain.ParseAmount(item.Amount)
		checked(t, err)
		amount = amount.Add(price.Mul(decimal.NewFromInt(item.Quantity)))
	}
	id := f.approve(t, op.OrderID, actor, number, domain.OwnerRefund, domain.Refund, amount,
		db.Object{"payment_op_id": op.ID, "line_indexes": indexes})
	return rules.Refund{OrderID: op.OrderID, ApprovalID: id, PaymentOpID: op.ID, Amount: amount, Receipt: r}
}

func TestRefundRequiresPaymentOwnerAndRemainingBalance(t *testing.T) {
	f := setup(t)
	ctx := t.Context()
	result, err := f.guard.CreatePayment(ctx, f.charge)
	checked(t, err)
	op, err := db.ByApproval(ctx, f.store, f.charge.OrderID, domain.Diagnostics, f.charge.ApprovalID)
	checked(t, err)
	refund := f.refund(t, op, owner, 30, []int{0})
	_, err = f.guard.CreateRefund(ctx, refund)
	expectDenial(t, err, "refund_payment")
	_, err = f.fake.Pay(mcp.Text(result, "id"), true)
	checked(t, err)
	f.poller.Tick(ctx)
	_, err = f.guard.CreateRefund(ctx, f.refund(t, op, master, 31, []int{0}))
	expectDenial(t, err, "owner")
	for range 2 {
		raw, err := f.guard.CreateRefund(ctx, refund)
		checked(t, err)
		if raw["status"] != domain.Succeeded {
			t.Fatalf("refund status: %v", raw)
		}
	}
	f.poller.Tick(ctx)
	_, err = f.guard.CreateRefund(ctx, f.refund(t, op, owner, 32, []int{0}))
	expectDenial(t, err, "refund_balance")
	if f.fake.Calls("create_refund") != 1 {
		t.Fatal("duplicate refund write")
	}
}

func TestRefundRequiresVerifiedHistory(t *testing.T) {
	f := setup(t)
	op := f.settleDiagnostics(t)
	refund := f.refund(t, op, owner, 30, []int{0})
	for _, tc := range []struct {
		name, reason string
		intercept    transportFunc
	}{
		{"provider payment pending", "refund_payment", func(ctx context.Context, tool string, args mcp.Object) (mcp.Object, error) {
			result, err := f.fake.Request(ctx, tool, args)
			if tool == "get_payment" && err == nil {
				result["status"] = domain.Pending
			}
			return result, err
		}},
		{"unavailable history", "refund_read", func(ctx context.Context, tool string, args mcp.Object) (mcp.Object, error) {
			if tool == "get_refunds_list" {
				return nil, mcp.ErrUnavailable
			}
			return f.fake.Request(ctx, tool, args)
		}},
		{"existing provider refund", "refund_balance", func(ctx context.Context, tool string, args mcp.Object) (mcp.Object, error) {
			if tool == "get_refunds_list" {
				return mcp.Object{"items": []any{mcp.Object{"id": "external", "payment_id": op.PaymentID,
					"status": domain.Pending, "amount": mcp.Object{"value": "0.01", "currency": "RUB"}}}}, nil
			}
			return f.fake.Request(ctx, tool, args)
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g := rules.New(f.store, tc.intercept, "https://t.me/", nil)
			_, err := g.CreateRefund(t.Context(), refund)
			expectDenial(t, err, tc.reason)
			f.audit(t, "create_refund", tc.reason, op.OrderID, false)
		})
	}
	if f.fake.Calls("create_refund") != 0 {
		t.Fatal("refund issued with unverified balance")
	}
}

func TestRefundLineOverlapAndExternalReconciliation(t *testing.T) {
	f := setup(t)
	f.settleDiagnostics(t)
	ctx := t.Context()
	order := f.charge.OrderID
	draft, err := f.orders.Propose(ctx, order, master, []domain.Request{
		{Code: "FILTER_OIL", Quantity: decimal.NewFromInt(1)},
		{Code: "OIL_CHANGE", Quantity: decimal.NewFromInt(1)},
	}, nil, nil, nil)
	checked(t, err)
	checked(t, f.orders.Confirm(ctx, order, draft.Revision, action(master, 10)))
	checked(t, f.orders.Begin(ctx, order, master))
	_, err = f.billing.FinishWork(ctx, order, action(master, 11))
	checked(t, err)
	result, err := f.billing.ChooseCheckout(ctx, order, action(client, 12), domain.Final, "invoice", "", nil)
	checked(t, err)
	paymentID, err := f.fake.Pay(mcp.Text(result, "id"), false)
	checked(t, err)
	f.poller.Tick(ctx)
	op, err := db.One(f.store.QueryRow(ctx, "select "+db.PaymentColumns+" from payment_ops where payment_id=$1", paymentID), db.ScanPayment)
	checked(t, err)
	if op == nil || op.Status != domain.Succeeded {
		t.Fatal("invoice payment missing")
	}
	first := f.refund(t, op, owner, 20, []int{0})

	const externalID = "external"
	handle := transportFunc(func(ctx context.Context, tool string, args mcp.Object) (mcp.Object, error) {
		if tool == "get_refunds_list" {
			result, err := f.fake.Request(ctx, tool, args)
			if err != nil {
				return nil, err
			}
			result["items"] = append(result["items"].([]any), mcp.Object{"id": externalID, "payment_id": paymentID,
				"status": domain.Succeeded, "amount": mcp.Object{"value": "0.01", "currency": "RUB"}})
			return result, nil
		}
		return f.fake.Request(ctx, tool, args)
	})
	g := rules.New(f.store, handle, "https://t.me/", nil)
	_, err = g.CreateRefund(ctx, first)
	expectDenial(t, err, "refund_external_review")
	checked(t, g.ReconcileExternalRefund(ctx, f.orders.BusinessID, op.ID, externalID, []int{0}, action(owner, 23)))
	_, err = g.CreateRefund(ctx, first)
	expectDenial(t, err, "refund_lines")
	wrong := f.refund(t, op, owner, 21, []int{1})
	wrong.Receipt.Items[0].Description = "Other service"
	_, err = g.CreateRefund(ctx, wrong)
	expectDenial(t, err, "receipt")
	_, err = g.CreateRefund(ctx, f.refund(t, op, owner, 22, []int{1}))
	checked(t, err)
	if f.fake.Calls("create_refund") != 1 {
		t.Fatal("unexpected provider write count")
	}
}
