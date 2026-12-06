package rules_test

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/leksika1/master-kassa/go/internal/bot"
	"github.com/leksika1/master-kassa/go/internal/config"
	"github.com/leksika1/master-kassa/go/internal/db"
	"github.com/leksika1/master-kassa/go/internal/domain"
	"github.com/leksika1/master-kassa/go/internal/mcp"
	"github.com/leksika1/master-kassa/go/internal/ownerqa"
	"github.com/leksika1/master-kassa/go/internal/rules"
	sdk "github.com/modelcontextprotocol/go-sdk/mcp"
	"github.com/shopspring/decimal"
)

type digestMessenger func(context.Context, int64, string) error

func (send digestMessenger) SendMessage(ctx context.Context, id int64, text string) error {
	return send(ctx, id, text)
}

func TestCheckoutRestoresSavedLinkAndConfirmedCancellation(t *testing.T) {
	f := setup(t)
	ctx := t.Context()
	orderID := f.charge.OrderID
	_, view, err := f.billing.ClientCheckoutView(ctx, orderID, client)
	checked(t, err)
	if view.Kind != "diagnostics_offer" || view.Data["welcome"] != false {
		t.Fatalf("unexpected diagnostics offer: %+v", view)
	}
	result, err := f.guard.CreatePayment(ctx, f.charge)
	checked(t, err)
	_, view, err = f.billing.ClientCheckoutView(ctx, orderID, client)
	checked(t, err)
	if view.Kind != "checkout" || view.Data["url"] != mcp.CheckoutURL(result) || f.fake.Calls("create_payment") != 1 {
		t.Fatalf("checkout was not restored from the saved operation: %+v", view)
	}
	if _, _, err := f.billing.ClientCheckoutView(ctx, orderID, owner); err == nil {
		t.Fatal("checkout disclosed to an unbound Telegram user")
	}
	_, err = f.store.Exec(ctx, "update payment_ops set status='canceled' where work_order_id=$1", orderID)
	checked(t, err)
	_, view, err = f.billing.ClientCheckoutView(ctx, orderID, client)
	checked(t, err)
	if view.Kind != "payment_failed_client" || view.Data["purpose"] != domain.Diagnostics || view.Data["operation_id"] == nil {
		t.Fatalf("canceled operation did not expose its retry control: %+v", view)
	}
}

func TestDiagnosticsNoticesCommitBeforeReceiptRead(t *testing.T) {
	f := setup(t)
	ctx := t.Context()
	result, err := f.guard.CreatePayment(ctx, f.charge)
	checked(t, err)
	_, err = f.fake.Pay(mcp.Text(result, "id"), true)
	checked(t, err)
	receiptReads := 0
	f.poller.Guard = rules.New(f.store, transportFunc(func(ctx context.Context, tool string, args mcp.Object) (mcp.Object, error) {
		if tool == "get_receipts" {
			receiptReads++
			order, err := f.orders.MasterOrder(ctx, f.charge.OrderID, master)
			checked(t, err)
			var notices int
			checked(t, f.store.QueryRow(ctx, `select count(*) from notifications where work_order_id=$1 and
				((kind='diagnostics_paid_master' and recipient=$2) or (kind='diagnostics_paid_client' and recipient=$3))`, order.ID, master, client).Scan(&notices))
			if order.Status != domain.DiagnosticsPaid || notices != 2 {
				t.Fatalf("checkout is not reconciled before the receipt lookup: %s, %d notices", order.Status, notices)
			}
		}
		return f.fake.Request(ctx, tool, args)
	}), "https://t.me/", nil)
	f.poller.Tick(ctx)
	if receiptReads != 1 {
		t.Fatalf("expected a single receipt lookup, got %d", receiptReads)
	}
}

func TestInvoiceWithNullStructuredResultPersistsCheckout(t *testing.T) {
	f := setup(t)
	ctx := t.Context()
	f.settleDiagnostics(t)
	order := f.charge.OrderID
	draft, err := f.orders.Propose(ctx, order, master, []domain.Request{{Code: "FILTER_OIL", Quantity: decimal.NewFromInt(1)}}, nil, nil, nil)
	checked(t, err)
	checked(t, f.orders.Confirm(ctx, order, draft.Revision, action(master, 10)))
	checked(t, f.orders.Begin(ctx, order, master))
	_, err = f.billing.FinishWork(ctx, order, action(master, 11))
	checked(t, err)

	const id, link = "invoice-from-text", "https://checkout.example.invalid/invoice"
	server := sdk.NewServer(&sdk.Implementation{Name: "fixture", Version: "1"}, nil)
	server.AddTool(&sdk.Tool{Name: "create_invoice", InputSchema: mcp.Object{"type": "object"}},
		func(_ context.Context, req *sdk.CallToolRequest) (*sdk.CallToolResult, error) {
			var args mcp.Object
			if err := json.Unmarshal(req.Params.Arguments, &args); err != nil {
				return nil, err
			}
			raw, err := json.Marshal(mcp.Object{"id": id, "status": "pending", "url": link, "amount": args["amount"]})
			return &sdk.CallToolResult{
				StructuredContent: json.RawMessage("null"),
				Content:           []sdk.Content{&sdk.TextContent{Text: string(raw)}},
			}, err
		})
	httpServer := httptest.NewServer(sdk.NewStreamableHTTPHandler(func(*http.Request) *sdk.Server { return server }, nil))
	t.Cleanup(httpServer.Close)
	transport, err := mcp.NewReal(httpServer.URL, "mcp-fixture-token", 2*time.Second, 1)
	checked(t, err)
	f.billing.Guard = rules.New(f.store, transport, "https://t.me/", nil)
	_, err = f.billing.ChooseCheckout(ctx, order, action(client, 12), domain.Final, "invoice", "", nil)
	checked(t, err)
	saved, err := db.One(f.store.QueryRow(ctx, "select "+db.PaymentColumns+" from payment_ops where work_order_id=$1 and purpose='final'", order), db.ScanPayment)
	checked(t, err)
	if saved.InvoiceID != id || mcp.CheckoutURL(saved.Result) != link || saved.Status != domain.Pending {
		t.Fatalf("invoice was not saved: %+v", saved)
	}
}

func TestDigestRunsAtMidnightBoundaryWhileInvoiceReadIsBlocked(t *testing.T) {
	f := setup(t)
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	_, err := f.guard.CreatePayment(ctx, f.charge)
	checked(t, err)
	invoiceID := fmt.Sprintf("blocked-invoice-%d", f.charge.OrderID)
	_, err = f.store.Exec(ctx, "update payment_ops set payment_id=null,invoice_id=$2 where work_order_id=$1", f.charge.OrderID, invoiceID)
	checked(t, err)

	blocked := make(chan struct{})
	f.poller.Guard = rules.New(f.store, transportFunc(func(ctx context.Context, tool string, args mcp.Object) (mcp.Object, error) {
		if tool == "get_invoice" && args["id"] == invoiceID {
			close(blocked)
			<-ctx.Done()
			return nil, ctx.Err()
		}
		return f.fake.Request(ctx, tool, args)
	}), "https://t.me/", nil)
	before := time.Date(2026, 12, 6, 23, 58, 50, 0, time.FixedZone("MSK", 3*60*60))
	access, err := db.AccessSchema(ctx, f.store)
	checked(t, err)
	key := fmt.Sprintf("%d:%d:2026-12-06", f.orders.BusinessID, owner)
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		checked(t, f.store.Tx(ctx, func(tx pgx.Tx) error {
			if !access {
				_, err := tx.Exec(ctx, "delete from audit_log where reason=$1", key)
				return err
			}
			for _, query := range []string{
				"delete from digest_deliveries where participant_id in (select id from business_participants where business_id=$1)",
				"delete from audit_log where reason in (select 'participant:' || id from business_participants where business_id=$1)",
				"delete from business_participants where business_id=$1",
			} {
				if _, err := tx.Exec(ctx, query, f.orders.BusinessID); err != nil {
					return err
				}
			}
			return nil
		}))
	})
	store := ownerqa.NewPostgresStore(f.store, access)
	digest := ownerqa.NewDigestSchedule(ownerqa.New(store, int64(f.orders.BusinessID), nil, nil, nil,
		digestMessenger(func(_ context.Context, id int64, text string) error {
			if id != owner || !strings.Contains(text, "Сводка за 05.12.2026") {
				return fmt.Errorf("unexpected digest for %d: %s", id, text)
			}
			return nil
		}), nil, nil), 23*time.Hour+59*time.Minute)
	completed := make(chan error, 1)
	f.poller.RegisterPeriodic(ownerqa.DigestSent, time.Millisecond, func(ctx context.Context) error {
		if err := digest.Tick(ctx, before); err != nil {
			return err
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-blocked:
		}
		at := before.Add(10 * time.Second)
		err := digest.Tick(ctx, at)
		select {
		case completed <- err:
		default:
		}
		return err
	})
	done := make(chan struct{})
	go func() {
		defer close(done)
		f.poller.Run(ctx)
	}()
	defer func() {
		cancel()
		<-done
	}()
	select {
	case err := <-completed:
		checked(t, err)
		event, err := store.LatestDigest(ctx, key)
		checked(t, err)
		if event.Tool != ownerqa.DigestSent {
			t.Fatalf("digest at 23:59 was not delivered: %+v", event)
		}
	case <-time.After(time.Second):
		t.Fatal("blocked get_invoice prevented the digest tick before midnight")
	}
}

func TestUnknownPaymentStatusPreservesPendingOperation(t *testing.T) {
	for _, status := range []string{"expired", "paid", "unknown", "waiting_for_capture", "succeeded"} {
		t.Run(status, func(t *testing.T) {
			f := setup(t)
			ctx := t.Context()
			result, err := f.guard.CreatePayment(ctx, f.charge)
			checked(t, err)
			f.poller.Guard = rules.New(f.store, transportFunc(func(ctx context.Context, tool string, args mcp.Object) (mcp.Object, error) {
				row, err := f.fake.Request(ctx, tool, args)
				if tool == "get_payment" && err == nil {
					row["status"] = status
					if status == "succeeded" {
						row["amount"] = domain.Amount{Value: "0.01", Currency: "RUB"}
					}
				}
				return row, err
			}), "https://t.me/", nil)
			f.poller.Tick(ctx)
			op, err := db.ByApproval(ctx, f.store, f.charge.OrderID, domain.Diagnostics, f.charge.ApprovalID)
			checked(t, err)
			order, err := f.orders.MasterOrder(ctx, f.charge.OrderID, master)
			checked(t, err)
			if op.Status != domain.Pending || op.PaymentID != result["id"] || op.Reconciled != nil || order.Status != domain.Accepted {
				t.Fatalf("unexpected finalization: payment=%s order=%s", op.Status, order.Status)
			}
			_, err = f.billing.ChooseCheckout(ctx, order.ID, action(client, 101), domain.Diagnostics, "link", "", &op.ID)
			if err == nil || f.fake.Calls("create_payment") != 1 {
				t.Fatalf("unconfirmed payment was eligible for retry: %v", err)
			}
		})
	}
}

func TestPaymentReceiptRequiresLinkageAndExactTotalAcrossPages(t *testing.T) {
	f := setup(t)
	ctx := t.Context()
	result, err := f.guard.CreatePayment(ctx, f.charge)
	checked(t, err)
	id, err := f.fake.Pay(mcp.Text(result, "id"), false)
	checked(t, err)
	page, err := f.fake.Request(ctx, "get_receipts", mcp.Object{"payment_id": id})
	checked(t, err)
	good := page["items"].([]any)[0].(mcp.Object)
	delete(good, "payment_id")
	pages := 0
	registered := false
	f.poller.Guard = rules.New(f.store, transportFunc(func(ctx context.Context, tool string, args mcp.Object) (mcp.Object, error) {
		if tool != "get_receipts" {
			return f.fake.Request(ctx, tool, args)
		}
		pages++
		if args["payment_id"] != id {
			t.Fatalf("receipt scope = %v", args)
		}
		if args["cursor"] == "next" {
			items := []any{}
			if registered {
				items = append(items, good)
			}
			return mcp.Object{"items": items}, nil
		}
		wrong := []any{
			mcp.Object{"type": "payment", "payment_id": id, "status": "succeeded"},
			mcp.Object{"type": "payment", "id": "foreign", "payment_id": "other", "status": "succeeded", "items": good["items"]},
			mcp.Object{"type": "payment", "id": "wrong-total", "payment_id": id, "status": "succeeded", "items": []any{
				mcp.Object{"description": "Diagnostic", "quantity": 2, "amount": domain.AmountOf(f.charge.Amount), "vat_code": 1},
			}},
		}
		return mcp.Object{"items": wrong, "next_cursor": "next"}, nil
	}), "https://t.me/", nil)
	for _, valid := range []bool{false, true} {
		registered = valid
		f.poller.Tick(ctx)
		op, err := db.ByApproval(ctx, f.store, f.charge.OrderID, domain.Diagnostics, f.charge.ApprovalID)
		checked(t, err)
		var notices int
		checked(t, f.store.QueryRow(ctx, "select count(*) from notifications where work_order_id=$1 and kind='paid_client'", op.OrderID).Scan(&notices))
		wantStatus, wantNotices := "", 0
		if valid {
			wantStatus, wantNotices = domain.Succeeded, 1
		}
		if op.Status != domain.Succeeded || op.ReceiptStatus != wantStatus || notices != wantNotices {
			t.Fatalf("valid=%v: payment=%s receipt=%s notices=%d", valid, op.Status, op.ReceiptStatus, notices)
		}
	}
	if pages != 4 {
		t.Fatalf("read %d receipt pages", pages)
	}
}

func TestRecoverExtraPaymentOnlyAfterConfirmedPreSendFailure(t *testing.T) {
	for _, tc := range []struct {
		name, firstStatus string
		err               error
	}{
		{"not_sent", domain.NotSent, mcp.ErrNotSent},
		{"unknown", domain.Unknown, mcp.ErrUnavailable},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := setup(t)
			f.settleDiagnostics(t)
			ctx := t.Context()
			order := f.charge.OrderID
			checked(t, f.billing.SetLimit(ctx, order, action(client, 3), decimal.NewFromInt(3100), false, 0, nil))
			charge := f.extra(t, 10, "FILTER_AIR", true)
			draft := f.approve(t, order, master, 15, "extra_draft", domain.Extra, charge.Amount,
				db.Object{"state": "done", "done": true, "consent_id": charge.ApprovalID, "master_id": charge.MasterID, "mode": "card"})
			_, err := f.store.Exec(ctx, "update estimate_lines set revision=$2 where approval_id=$1", charge.MasterID, draft)
			checked(t, err)
			attempts := 0
			f.guard = rules.New(f.store, transportFunc(func(ctx context.Context, tool string, args mcp.Object) (mcp.Object, error) {
				if tool == "create_payment" {
					attempts++
					if attempts == 1 {
						return nil, tc.err
					}
				}
				return f.fake.Request(ctx, tool, args)
			}), "https://t.me/", nil)
			f.billing.Guard, f.poller.Guard = f.guard, f.guard
			runtime := bot.Runtime{Orders: f.orders, Billing: f.billing, Poller: f.poller}
			checked(t, runtime.RegisterFeatures(ctx, config.Settings{}, nil))
			_, err = f.guard.CreatePayment(ctx, charge)
			expectDenial(t, err, tc.firstStatus)
			original, err := db.ByApproval(ctx, f.store, order, domain.Extra, charge.ApprovalID)
			checked(t, err)
			f.poller.Tick(ctx)
			if attempts != 1 {
				t.Fatal("retried before the one-minute delay")
			}
			_, err = f.store.Exec(ctx, "update payment_ops set created_at=$2 where id=$1", original.ID, time.Now().Add(-5*time.Minute))
			checked(t, err)
			f.poller.Tick(ctx)
			f.poller.Tick(ctx)
			saved, err := db.ByApproval(ctx, f.store, order, domain.Extra, charge.ApprovalID)
			checked(t, err)
			wantAttempts, wantStatus := 1, domain.Unknown
			if tc.firstStatus == domain.NotSent {
				wantAttempts, wantStatus = 2, domain.Succeeded
			}
			if attempts != wantAttempts || saved.ID != original.ID || saved.Status != wantStatus {
				t.Fatalf("attempts=%d id=%d status=%s, original id=%d", attempts, saved.ID, saved.Status, original.ID)
			}
		})
	}
}
