package bot

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/leksika1/master-kassa/go/internal/config"
	"github.com/leksika1/master-kassa/go/internal/db"
)

func TestPollingCommitsContiguousPrefixAcrossRestart(t *testing.T) {
	dsn := os.Getenv("GO_TEST_DATABASE_URL")
	if dsn == "" {
		t.Skip("GO_TEST_DATABASE_URL is required")
	}
	ctx, cancel := context.WithTimeout(t.Context(), 10*time.Second)
	defer cancel()
	store, err := db.Open(ctx, config.PostgresURL(dsn))
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	// Use a bot ID independent of the production fixtures.
	journal := db.TelegramUpdates{DB: store, BotID: time.Now().UnixNano()}
	defer func() {
		cleanup, done := context.WithTimeout(context.Background(), 3*time.Second)
		defer done()
		if _, err := journal.Receive(cleanup, 31, nil); err != nil {
			t.Error(err)
		}
	}()
	updates := []struct {
		id, chat int64
		text     string
	}{{11, 5, "/slow"}, {17, 5, "/same"}, {30, 6, "/fast"}}
	var accepted atomic.Int64
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var request struct{ Offset int64 }
		if err := json.NewDecoder(r.Body).Decode(&request); err != nil {
			http.Error(w, "invalid request", 400)
			return
		}
		if request.Offset > accepted.Load() {
			accepted.Store(request.Offset)
		}
		var batch []string
		for _, v := range updates {
			if v.id >= accepted.Load() {
				batch = append(batch, fmt.Sprintf(`{"update_id":%d,"message":{"message_id":%d,"from":{"id":%d},"chat":{"id":%d,"type":"private"},"text":"%s"}}`, v.id, v.id, v.chat, v.chat, v.text))
			}
		}
		if len(batch) == 0 {
			select {
			case <-time.After(10 * time.Millisecond):
			case <-r.Context().Done():
				return
			}
		}
		_, _ = fmt.Fprintf(w, `{"ok":true,"result":[%s]}`, strings.Join(batch, ","))
	}))
	defer server.Close()
	api := &API{Base: server.URL, HTTP: server.Client(), Token: "test"}
	var fast, same atomic.Int32
	started := make(chan struct{}, 1)
	newRuntime := func(block bool) *Runtime {
		return &Runtime{API: api, Updates: journal, features: &featureRoutes{sessions: map[int64]*featureSession{}, commands: map[string]featureCommand{
			"slow": func(ctx context.Context, _ *Message, _ string, s *featureSession) error {
				if block {
					started <- struct{}{}
					<-ctx.Done()
					return ctx.Err()
				}
				s.SetState("first")
				return nil
			},
			"same": func(_ context.Context, _ *Message, _ string, s *featureSession) error {
				same.Add(1)
				if s.State() != "first" {
					t.Error("same-chat handler ran ahead of the first one")
				}
				return nil
			},
			"fast": func(context.Context, *Message, string, *featureSession) error { fast.Add(1); return nil },
		}}}
	}
	hard, abort := context.WithCancel(ctx)
	first := newRuntime(true)
	done := make(chan error, 1)
	go func() { done <- first.RunWithShutdown(hard, context.Background()) }()
	defer abort()
	select {
	case <-started:
	case <-ctx.Done():
		t.Fatal("first chat did not start")
	}
	for {
		var found bool
		err := store.QueryRow(ctx, "select exists(select 1 from handled_telegram_updates where bot_id=$1 and update_id=30)", journal.BotID).Scan(&found)
		if err != nil {
			t.Fatal(err)
		}
		if found {
			break
		}
		select {
		case <-time.After(15 * time.Millisecond):
		case <-ctx.Done():
			t.Fatal("later chat did not complete during the earlier chat")
		}
	}
	if fast.Load() != 1 || same.Load() != 0 || accepted.Load() > 11 {
		t.Fatalf("prefix crossed before restart: %d, %d, %d", fast.Load(), same.Load(), accepted.Load())
	}
	abort()
	<-done
	stopping, stop := context.WithCancel(ctx)
	defer stop()
	second := newRuntime(false)
	go func() { done <- second.Run(stopping) }()
	for accepted.Load() < 31 {
		select {
		case err := <-done:
			t.Fatalf("restart exited: %v", err)
		case <-time.After(15 * time.Millisecond):
		case <-ctx.Done():
			t.Fatal("completed prefix was not acknowledged")
		}
	}
	stop()
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	if fast.Load() != 1 || same.Load() != 1 {
		t.Fatalf("wrong replay counts: fast=%d same=%d", fast.Load(), same.Load())
	}
	var count int
	if err := store.QueryRow(ctx, "select count(*) from handled_telegram_updates where bot_id=$1", journal.BotID).Scan(&count); err != nil || count != 0 {
		t.Fatalf("acknowledged rows remain: count=%d, err=%v", count, err)
	}
}

func TestPollingRunsAtMostEightChats(t *testing.T) {
	ctx, cancel := context.WithTimeout(t.Context(), 3*time.Second)
	defer cancel()
	p := newPendingUpdates()
	started := make(chan int64, 9)
	release := make(chan struct{})
	r := &Runtime{features: &featureRoutes{sessions: map[int64]*featureSession{}, commands: map[string]featureCommand{
		"test": func(ctx context.Context, m *Message, _ string, _ *featureSession) error {
			started <- m.Chat.ID
			select {
			case <-release:
			case <-ctx.Done():
			}
			return nil
		},
	}}}
	var batch []Update
	for id := int64(1); id <= 9; id++ {
		m := &Message{ID: id, From: &User{ID: id}, Text: "/test"}
		m.Chat.ID, m.Chat.Type = id, "private"
		batch = append(batch, Update{ID: id, Message: m})
	}
	if err := p.receive(ctx, nil, batch, 0, 0); err != nil {
		t.Fatal(err)
	}
	p.start(ctx, ctx, r)
	for range 8 {
		select {
		case id := <-started:
			if id == 9 {
				t.Fatal("ninth chat started before a slot opened")
			}
		case <-ctx.Done():
			t.Fatal("eight chats did not start")
		}
	}
	if len(p.active) != 8 {
		t.Fatal(len(p.active))
	}
	close(release)
	for len(p.active) > 0 {
		if err := p.complete(<-p.results); err != nil {
			t.Fatal(err)
		}
	}
	p.advance(0)
	p.start(ctx, ctx, r)
	select {
	case id := <-started:
		if id != 9 {
			t.Fatal(id)
		}
	case <-ctx.Done():
		t.Fatal("ninth chat did not start")
	}
	if err := p.complete(<-p.results); err != nil {
		t.Fatal(err)
	}
}
