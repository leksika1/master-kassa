package main

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"github.com/leksika1/master-kassa/go/internal/config"
	"github.com/leksika1/master-kassa/go/internal/db"
)

func TestStartupRetriesGetMeAndRunsWorkers(t *testing.T) {
	dsn := os.Getenv("GO_TEST_DATABASE_URL")
	if dsn == "" {
		t.Skip("GO_TEST_DATABASE_URL is required")
	}
	var profiles, polls atomic.Int32
	sent := make(chan string, 8)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/bottest/getMe":
			if profiles.Add(1) == 1 {
				http.Error(w, "unavailable", 503)
				return
			}
			_, _ = io.WriteString(w, `{"ok":true,"result":{"id":1,"username":"testbot"}}`)
		case "/bottest/getUpdates":
			if polls.Add(1) == 1 {
				_, _ = io.WriteString(w, `{"ok":true,"result":[{"update_id":1,"message":{"message_id":5,"from":{"id":202},"chat":{"id":202,"type":"private"},"text":"/owner"}}]}`)
			} else {
				select {
				case <-r.Context().Done():
					return
				case <-time.After(50 * time.Millisecond):
				}
				_, _ = io.WriteString(w, `{"ok":true,"result":[]}`)
			}
		case "/bottest/sendMessage":
			var m struct{ Text string }
			if err := json.NewDecoder(r.Body).Decode(&m); err != nil {
				http.Error(w, "bad body", 400)
				return
			}
			sent <- m.Text
			_, _ = io.WriteString(w, `{"ok":true,"result":{"message_id":8}}`)
		default:
			http.NotFound(w, r)
		}
	}))
	defer server.Close()
	key := "go-startup-" + uuid.NewString()
	catalog, err := filepath.Abs("../../../codifiers/auto_service.yaml")
	if err != nil {
		t.Fatal(err)
	}
	for key, value := range map[string]string{
		"DATABASE_URL": dsn, "CODIFIER_PATH": catalog, "BUSINESS_KEY": key, "TELEGRAM_API_BASE": server.URL,
		"TELEGRAM_BOT_TOKEN": "test", "MASTER_TG_IDS": "101", "OWNER_TG_IDS": "202", "MCP_MODE": "fake",
		"PRODUCTION": "false", "OWNER_DIGEST_ENABLED": "true", "OWNER_DIGEST_TIME": "00:00",
		"LLM_API_KEY": "", "LLM_MODEL": "", "STT_MODE": "local", "POLL_SECONDS": "0.02",
	} {
		t.Setenv(key, value)
	}
	store, err := db.Open(t.Context(), config.PostgresURL(dsn))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(store.Close)
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		err := store.Tx(ctx, func(tx pgx.Tx) error {
			var id int
			err := tx.QueryRow(ctx, "select id from businesses where key=$1", key).Scan(&id)
			if err == pgx.ErrNoRows {
				return nil
			}
			if err != nil {
				return err
			}
			for _, query := range []string{
				"delete from audit_log where tool like 'owner_digest%' and reason in (select 'participant:'||id from business_participants where business_id=$1)",
				"delete from digest_deliveries where participant_id in (select id from business_participants where business_id=$1)",
				"delete from business_participants where business_id=$1",
				"delete from businesses where id=$1",
			} {
				if _, err := tx.Exec(ctx, query, id); err != nil {
					return err
				}
			}
			return nil
		})
		if err != nil {
			t.Error(err)
		}
	})
	ctx, stop := context.WithCancel(t.Context())
	done := make(chan error, 1)
	go func() { done <- run(ctx) }()
	finished := false
	defer func() {
		stop()
		if !finished {
			select {
			case err := <-done:
				if err != nil {
					t.Error(err)
				}
			case <-time.After(8 * time.Second):
				t.Error("bot did not stop")
			}
		}
	}()
	timeout := time.After(9 * time.Second)
	var command, digest bool
	for !command || !digest {
		select {
		case err := <-done:
			finished = true
			t.Fatalf("startup exited after %d getMe attempts: %v", profiles.Load(), err)
		case text := <-sent:
			command = command || strings.Contains(text, "Активных заказов")
			digest = digest || strings.Contains(text, "Сводка за")
		case <-timeout:
			t.Fatalf("startup incomplete: attempts=%d command=%t digest=%t", profiles.Load(), command, digest)
		}
	}
	if profiles.Load() != 2 {
		t.Fatalf("getMe attempts=%d", profiles.Load())
	}
}
