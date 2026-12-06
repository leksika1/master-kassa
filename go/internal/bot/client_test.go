package bot

import (
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"testing"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"github.com/leksika1/master-kassa/go/internal/claims"
	"github.com/leksika1/master-kassa/go/internal/codifier"
	"github.com/leksika1/master-kassa/go/internal/config"
	"github.com/leksika1/master-kassa/go/internal/db"
	"github.com/leksika1/master-kassa/go/internal/extrawork"
	"github.com/leksika1/master-kassa/go/internal/services"
	"github.com/shopspring/decimal"
)

func TestCustomLimitPromptLeavesExtraAndClaimRoutesAvailable(t *testing.T) {
	const master, client int64 = 101, 202
	dsn := os.Getenv("GO_TEST_DATABASE_URL")
	if dsn == "" {
		t.Skip("GO_TEST_DATABASE_URL is required")
	}
	ctx := t.Context()
	store, err := db.Open(ctx, config.PostgresURL(dsn))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(store.Close)
	catalog, err := codifier.Load("../../../codifiers/auto_service.yaml")
	if err != nil {
		t.Fatal(err)
	}
	business, err := services.Bootstrap(ctx, store, config.Settings{BusinessKey: "go-limit-" + uuid.NewString(), Masters: []int64{master}}, catalog)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		cleanup, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		if err := store.Tx(cleanup, func(tx pgx.Tx) error {
			for _, query := range []string{
				"delete from client_limits where work_order_id in (select id from work_orders where business_id=$1)",
				"delete from approvals where work_order_id in (select id from work_orders where business_id=$1)",
				"delete from estimate_lines where work_order_id in (select id from work_orders where business_id=$1)",
				"delete from work_orders where business_id=$1",
				"delete from assets where client_id in (select id from clients where business_id=$1)",
				"delete from clients where business_id=$1", "delete from businesses where id=$1",
			} {
				if _, err := tx.Exec(cleanup, query, business); err != nil {
					return err
				}
			}
			return nil
		}); err != nil {
			t.Error(err)
		}
	})
	orders := &services.Orders{DB: store, Catalog: catalog, BusinessID: business}
	order, err := orders.Create(ctx, master, "Клиент", "client@example.invalid", "Kia")
	if err != nil {
		t.Fatal(err)
	}
	if _, _, err = orders.Bind(ctx, order.Token, client); err != nil {
		t.Fatal(err)
	}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/bottest/sendMessage" {
			http.NotFound(w, r)
			return
		}
		_, _ = io.WriteString(w, `{"ok":true,"result":{"message_id":120}}`)
	}))
	defer server.Close()
	var extra, claim bool
	r := &Runtime{
		Billing: &services.Billing{Orders: orders},
		API:     &API{HTTP: server.Client(), Base: server.URL, Token: "test"},
		state:   map[int64]*dialog{},
		features: &featureRoutes{sessions: map[int64]*featureSession{},
			extraText: []extrawork.MessageHandler{func(_ context.Context, m extrawork.Message, _ *extrawork.Session) (bool, error) {
				if m.ReplyTo != 119 {
					return false, nil
				}
				extra = m.Text == "Оставьте только антифриз"
				return true, nil
			}},
			claimText: []func(context.Context, claims.Message, claims.Session) (bool, error){
				func(_ context.Context, m claims.Message, _ claims.Session) (bool, error) {
					claim = m.Text == "После ремонта снова течь"
					return true, nil
				},
			},
		},
	}
	message := func(id, reply int64, text string) *Message {
		m := &Message{ID: id, From: &User{ID: client}, Text: text}
		m.Chat.ID = client
		m.Chat.Type = "private"
		if reply != 0 {
			m.ReplyTo = &Message{ID: reply}
		}
		return m
	}
	err = r.changeLimit(ctx, &Callback{ID: "limit", From: User{ID: client}, Message: message(118, 0, "")}, "lim", order.ID, "0.custom")
	if err != nil {
		t.Fatal(err)
	}
	for _, m := range []*Message{message(121, 119, "Оставьте только антифриз"), message(122, 0, "После ремонта снова течь")} {
		if err := r.message(ctx, m); err != nil {
			t.Errorf("message %d was intercepted: %v", m.ID, err)
		}
	}
	if !extra || !claim {
		t.Errorf("missing feature routes: extra=%t claim=%t", extra, claim)
	}
	if err := r.message(ctx, message(123, 120, "2500")); err != nil {
		t.Fatal(err)
	}
	limit, err := db.GetLimit(ctx, store, order.ID)
	if err != nil || limit == nil || !limit.Amount.Equal(decimal.NewFromInt(2500)) {
		t.Fatalf("limit was not saved: %+v, %v", limit, err)
	}
}
