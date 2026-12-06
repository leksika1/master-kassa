package rules_test

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"github.com/leksika1/master-kassa/go/internal/codifier"
	"github.com/leksika1/master-kassa/go/internal/config"
	"github.com/leksika1/master-kassa/go/internal/db"
	"github.com/leksika1/master-kassa/go/internal/domain"
	"github.com/leksika1/master-kassa/go/internal/mcp"
	"github.com/leksika1/master-kassa/go/internal/rules"
	"github.com/leksika1/master-kassa/go/internal/services"
	"github.com/leksika1/master-kassa/go/internal/worker"
	"github.com/shopspring/decimal"
)

const master, client, owner int64 = 101, 202, 303

type fixture struct {
	store   *db.Store
	fake    *mcp.Fake
	guard   *rules.Guard
	orders  *services.Orders
	billing *services.Billing
	poller  *worker.Poller
	charge  rules.Charge
}

func checked(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}
func action(actor, number int64) rules.HumanAction {
	return rules.HumanAction{Actor: actor, MessageID: number, Event: fmt.Sprintf("msg:%d", number), Text: "Подтверждаю"}
}
func setup(t *testing.T) *fixture {
	t.Helper()
	url := os.Getenv("GO_TEST_DATABASE_URL")
	if url == "" {
		url = os.Getenv("E2E_DATABASE_URL")
	}
	if url == "" {
		t.Skip("Set GO_TEST_DATABASE_URL or E2E_DATABASE_URL to a database migrated by Alembic")
	}
	ctx := t.Context()
	store, err := db.Open(ctx, config.PostgresURL(url))
	checked(t, err)
	t.Cleanup(store.Close)
	catalog, err := codifier.Load(filepath.Join("..", "..", "..", "codifiers", "auto_service.yaml"))
	checked(t, err)
	business, err := services.Bootstrap(ctx, store, config.Settings{BusinessKey: "go-test-" + uuid.NewString(), Owners: []int64{owner}, Masters: []int64{master}}, catalog)
	checked(t, err)
	t.Cleanup(func() {
		cleanup, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		err := store.Tx(cleanup, func(tx pgx.Tx) error {
			for _, table := range []string{"notifications", "audit_log", "refund_ops", "payment_ops", "client_limits", "estimate_lines", "approvals"} {
				if _, err := tx.Exec(cleanup, "delete from "+table+" where work_order_id in (select id from work_orders where business_id=$1)", business); err != nil {
					return err
				}
			}
			for _, query := range []string{
				"delete from work_orders where business_id=$1",
				"delete from saved_payment_methods where client_id in (select id from clients where business_id=$1)",
				"delete from assets where client_id in (select id from clients where business_id=$1)",
				"delete from clients where business_id=$1",
				"delete from businesses where id=$1",
			} {
				if _, err := tx.Exec(cleanup, query, business); err != nil {
					return err
				}
			}
			return nil
		})
		if err != nil {
			t.Errorf("clean up test tenant: %v", err)
		}
	})
	f := &fixture{store: store, fake: mcp.NewFake()}
	f.guard = rules.New(store, f.fake, "https://t.me/", nil)
	f.orders = &services.Orders{DB: store, BusinessID: business, Catalog: catalog}
	f.billing = &services.Billing{Orders: f.orders, Guard: f.guard}
	f.poller = &worker.Poller{DB: store, Guard: f.guard, BusinessID: business, ReminderAfter: 24 * time.Hour}
	order, err := f.orders.Create(ctx, master, "Клиент", "user@example.invalid", "Kia Rio")
	checked(t, err)
	_, _, err = f.orders.Bind(ctx, order.Token, client)
	checked(t, err)
	_, err = f.billing.DiagnosticsReady(ctx, order.ID, action(master, 1))
	checked(t, err)
	line, err := services.DiagnosticLine(ctx, store, order.ID)
	checked(t, err)
	approval := f.approve(t, order.ID, client, 2, domain.ClientPayment, domain.Diagnostics, line.Total, db.Object{"mode": "link"})
	receipt, err := domain.BuildReceipt([]domain.Line{line.Line}, domain.Contact{Email: "user@example.invalid"}, order.Tax)
	checked(t, err)
	f.charge = rules.Charge{OrderID: order.ID, ApprovalID: approval, MasterID: *line.ApprovalID, Purpose: domain.Diagnostics, Mode: "link", Amount: line.Total, Receipt: receipt}
	return f
}

func (f *fixture) approve(t *testing.T, id int, actor, sequence int64, kind, purpose string, amount decimal.Decimal, data db.Object) int {
	t.Helper()
	row, err := rules.Approval(id, action(actor, sequence), kind, purpose, &amount, data)
	checked(t, err)
	approval, err := db.InsertApproval(t.Context(), f.store, row)
	checked(t, err)
	return approval
}

func expectDenial(t *testing.T, err error, reason string) {
	t.Helper()
	if !errors.Is(err, rules.Violation(reason)) {
		t.Fatalf("want %q denial, got %v", reason, err)
	}
}
func (f *fixture) audit(t *testing.T, tool, reason string, order int, allowed bool) {
	t.Helper()
	var found bool
	err := f.store.QueryRow(t.Context(), "select exists(select 1 from audit_log where work_order_id=$1 and tool=$2 and reason=$3 and allowed=$4)", order, tool, reason, allowed).Scan(&found)
	checked(t, err)
	if !found {
		t.Fatalf("missing audit decision: %s %s %v", tool, reason, allowed)
	}
}

func TestChargeDenials(t *testing.T) {
	for _, tc := range []struct {
		name, reason string
		change       func(*rules.Charge)
	}{
		{"missing order", "order", func(c *rules.Charge) { c.OrderID = -c.OrderID }},
		{"missing master", "master", func(c *rules.Charge) { c.MasterID = -1 }},
		{"missing customer consent", "client", func(c *rules.Charge) { c.ApprovalID = -1 }},
		{"mode", "mode", func(c *rules.Charge) { c.Mode = "card" }},
		{"amount precision", "amount", func(c *rules.Charge) { c.Amount = c.Amount.Add(decimal.RequireFromString("0.001")) }},
		{"contact", "receipt", func(c *rules.Charge) { c.Receipt.Customer = domain.Contact{} }},
		{"sum", "receipt", func(c *rules.Charge) { c.Receipt.Items[0].Amount.Value = "1800.01" }},
		{"too many items", "receipt", func(c *rules.Charge) {
			for range 101 {
				c.Receipt.Items = append(c.Receipt.Items, c.Receipt.Items[0])
			}
		}},
		{"zero quantity", "receipt", func(c *rules.Charge) { c.Receipt.Items[0].Quantity = 0 }},
		{"piece", "receipt", func(c *rules.Charge) { c.Receipt.Items[0].Measure = "liter" }},
		{"blank description", "receipt", func(c *rules.Charge) { c.Receipt.Items[0].Description = " " }},
		{"long description", "receipt", func(c *rules.Charge) { c.Receipt.Items[0].Description = strings.Repeat("я", 129) }},
		{"prepayment", "receipt", func(c *rules.Charge) { c.Receipt.Items[0].PaymentMode = "prepayment" }},
		{"different line with same price", "receipt", func(c *rules.Charge) { c.Receipt.Items[0].Description = "Подменённое описание" }},
		{"currency", "receipt", func(c *rules.Charge) { c.Receipt.Items[0].Amount.Currency = "USD" }},
		{"internet", "receipt", func(c *rules.Charge) { c.Receipt.Internet = false }},
		{"tax code", "receipt", func(c *rules.Charge) { c.Receipt.TaxSystemCode = 7 }},
		{"VAT", "receipt", func(c *rules.Charge) { c.Receipt.Items[0].VATCode = 0 }},
		{"payment subject", "receipt", func(c *rules.Charge) { c.Receipt.Items[0].PaymentSubject = "payment" }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := setup(t)
			tc.change(&f.charge)
			_, err := f.guard.CreatePayment(t.Context(), f.charge)
			expectDenial(t, err, tc.reason)
			f.audit(t, "create_payment", tc.reason, f.charge.OrderID, false)
			if f.charge.OrderID < 0 {
				// Unknown order IDs are retained in the journal even without a foreign key.
				_, err := f.store.Exec(t.Context(), "delete from audit_log where work_order_id=$1 and tool='create_payment' and reason='order'", f.charge.OrderID)
				checked(t, err)
			}
			if f.fake.Calls("create_payment") != 0 {
				t.Fatal("provider called after denial")
			}
		})
	}
}

func TestChargeUsesStoredAuthority(t *testing.T) {
	for _, tc := range []struct {
		name, reason, query string
		master              bool
	}{
		{"unfinished work", "work", "update estimate_lines set status='approved' where approval_id=$1", true},
		{"wrong master amount", "amount", "update approvals set amount=amount+1 where id=$1", true},
		{"expired client", "client", "update approvals set valid_until=now()-interval '1 second' where id=$1", false},
		{"unbound client", "client", "update approvals set actor_tg_id=999 where id=$1", false},
		{"wrong client amount", "client", "update approvals set amount=amount-1 where id=$1", false},
		{"foreign master", "master", "update approvals set actor_tg_id=999 where id=$1", true},
		{"blank consent", "client", "update approvals set raw_text=' ' where id=$1", false},
		{"future consent", "client", "update approvals set created_at=now()+interval '1 day' where id=$1", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := setup(t)
			id := f.charge.ApprovalID
			if tc.master {
				id = f.charge.MasterID
			}
			_, err := f.store.Exec(t.Context(), tc.query, id)
			checked(t, err)
			_, err = f.guard.CreatePayment(t.Context(), f.charge)
			expectDenial(t, err, tc.reason)
			f.audit(t, "create_payment", tc.reason, f.charge.OrderID, false)
		})
	}
}

type transportFunc func(context.Context, string, mcp.Object) (mcp.Object, error)

func (f transportFunc) Request(ctx context.Context, tool string, args mcp.Object) (mcp.Object, error) {
	return f(ctx, tool, args)
}
func TestConcurrentReservationAndDuplicate(t *testing.T) {
	f := setup(t)
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	entered := make(chan error, 1)
	release := make(chan struct{})
	transport := transportFunc(func(ctx context.Context, tool string, args mcp.Object) (mcp.Object, error) {
		op, err := db.ByApproval(ctx, f.store, f.charge.OrderID, f.charge.Purpose, f.charge.ApprovalID)
		if err == nil && (op == nil || op.Status != domain.Reserved || !mcp.Matches(args, op.Key)) {
			err = errors.New("provider invoked without durable reservation")
		}
		select {
		case entered <- err:
		default:
		}
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-release:
		}
		return f.fake.Request(ctx, tool, args)
	})
	g := rules.New(f.store, transport, "https://t.me/", nil)
	type outcome struct {
		data mcp.Object
		err  error
	}
	outcomes := make(chan outcome, 8)
	var goroutines sync.WaitGroup
	submit := func() {
		goroutines.Go(func() {
			data, err := g.CreatePayment(ctx, f.charge)
			outcomes <- outcome{data, err}
		})
	}
	defer func() { cancel(); goroutines.Wait() }()
	submit()
	select {
	case err := <-entered:
		checked(t, err)
	case <-ctx.Done():
		t.Fatal("provider did not receive the original reservation")
	}
	other := f.charge
	other.ApprovalID = f.approve(t, other.OrderID, client, 3, domain.ClientPayment, other.Purpose, other.Amount, db.Object{"mode": "link"})
	_, err := g.CreatePayment(ctx, other)
	expectDenial(t, err, "active")
	for range 7 {
		submit()
	}
	close(release)
	goroutines.Wait()
	close(outcomes)
	id := ""
	for result := range outcomes {
		checked(t, result.err)
		actual := mcp.Text(result.data, "id")
		if actual == "" || id != "" && actual != id {
			t.Fatalf("duplicate result changed identity: %v", result.data)
		}
		id = actual
	}
	if f.fake.Calls("create_payment") != 1 {
		t.Fatal("duplicate provider write")
	}
	f.audit(t, "create_payment", "reserved", f.charge.OrderID, true)
	f.audit(t, "create_payment", "duplicate", f.charge.OrderID, true)
	f.audit(t, "create_payment", "active", f.charge.OrderID, false)
}
func TestUnknownAndNotSent(t *testing.T) {
	t.Run("unknown held and notified", func(t *testing.T) {
		f := setup(t)
		f.fake.FailNext("create_payment", mcp.ErrUnavailable)
		for range 2 {
			_, err := f.guard.CreatePayment(t.Context(), f.charge)
			expectDenial(t, err, "unknown")
		}
		f.poller.Tick(t.Context())
		op, err := db.ByApproval(t.Context(), f.store, f.charge.OrderID, domain.Diagnostics, f.charge.ApprovalID)
		checked(t, err)
		var notices int
		err = f.store.QueryRow(t.Context(), "select count(*) from notifications where work_order_id=$1 and kind in ('provider_unknown','owner_reconciliation')", f.charge.OrderID).Scan(&notices)
		checked(t, err)
		if op.Status != domain.Unknown || notices != 2 || f.fake.Calls("create_payment") != 1 {
			t.Fatalf("unexpected unknown outcome or notices: %s %d", op.Status, notices)
		}
		f.audit(t, "create_payment", "provider_unknown", f.charge.OrderID, false)
	})
	t.Run("only not sent may retry the same approval", func(t *testing.T) {
		f := setup(t)
		f.fake.FailNext("create_payment", mcp.ErrNotSent)
		_, err := f.guard.CreatePayment(t.Context(), f.charge)
		expectDenial(t, err, "not_sent")
		first, err := db.ByApproval(t.Context(), f.store, f.charge.OrderID, domain.Diagnostics, f.charge.ApprovalID)
		checked(t, err)
		result, err := f.guard.CreatePayment(t.Context(), f.charge)
		checked(t, err)
		last, err := db.ByApproval(t.Context(), f.store, f.charge.OrderID, domain.Diagnostics, f.charge.ApprovalID)
		checked(t, err)
		if first.Status != domain.NotSent || last.Status != domain.Pending || first.ID != last.ID || first.Key == last.Key || result["id"] != last.PaymentID {
			t.Fatal("retry did not persist the new reservation on the same operation")
		}
		f.audit(t, "create_payment", "provider_not_sent", f.charge.OrderID, false)
	})
}
func TestAllReadToolsAreAllowedAndAudited(t *testing.T) {
	f := setup(t)
	for _, tool := range []string{"get_payment", "get_payments_list", "get_invoice", "get_refund", "get_refunds_list", "get_receipts"} {
		_, err := f.guard.Read(t.Context(), tool, mcp.Object{"id": "missing"}, &f.charge.OrderID)
		if err != nil && !errors.Is(err, mcp.ErrUnavailable) {
			t.Fatal(err)
		}
		f.audit(t, tool, "read", f.charge.OrderID, true)
		if f.fake.Calls(tool) != 1 {
			t.Fatalf("%s didn't reach provider", tool)
		}
	}
	if _, err := f.guard.Read(t.Context(), "create_payment", mcp.Object{}, &f.charge.OrderID); !errors.Is(err, rules.Violation("mode")) {
		t.Fatalf("write through read entry point: %v", err)
	}
}
