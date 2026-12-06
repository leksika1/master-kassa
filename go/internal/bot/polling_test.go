package bot

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func TestShutdownDrainsUpdateAndAcknowledgesOffset(t *testing.T) {
	accepted := make(chan struct{})
	release := make(chan struct{})
	var unblock sync.Once
	var sends atomic.Int32
	var offset atomic.Int64
	var ackTimeout atomic.Int64
	update := `{"update_id":41,"message":{"message_id":7,"from":{"id":5},"chat":{"id":5,"type":"private"},"text":"/probe"}}`
	polling := make(chan struct{}, 10)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		switch req.URL.Path {
		case "/bottest/sendMessage":
			if sends.Add(1) == 1 {
				close(accepted)
				select {
				case <-release:
				case <-req.Context().Done():
					return
				}
			}
			_, _ = io.WriteString(w, `{"ok":true,"result":{"message_id":8}}`)
		case "/bottest/getUpdates":
			var args struct{ Offset, Timeout int64 }
			_ = json.NewDecoder(req.Body).Decode(&args)
			if args.Offset >= 42 {
				offset.Store(args.Offset)
				ackTimeout.Store(args.Timeout)
			}
			if offset.Load() < 42 {
				_, _ = io.WriteString(w, `{"ok":true,"result":[`+update+`]}`)
			} else {
				select {
				case polling <- struct{}{}:
				default:
				}
				_, _ = io.WriteString(w, `{"ok":true,"result":[]}`)
			}
		default:
			http.NotFound(w, req)
		}
	}))
	defer server.Close()
	defer unblock.Do(func() { close(release) })
	api := &API{HTTP: server.Client(), Base: server.URL, Token: "test"}
	runtime := func() *Runtime {
		return &Runtime{API: api, features: &featureRoutes{sessions: map[int64]*featureSession{},
			commands: map[string]featureCommand{}}}
	}
	// The /orders route is a core command. Reuse the same dispatcher/send path with
	// a test command so the transport test does not depend on a database fixture.
	start := func() (context.CancelFunc, <-chan struct{}) {
		ctx, stop := context.WithCancel(t.Context())
		r := runtime()
		r.features.commands["probe"] = func(ctx context.Context, m *Message, _ string, _ *featureSession) error {
			return r.say(ctx, m.Chat.ID, "Активные заказы", nil)
		}
		done := make(chan struct{})
		go func() { defer close(done); r.Run(ctx) }()
		t.Cleanup(stop)
		return stop, done
	}
	stop, done := start()
	select {
	case <-accepted:
	case <-time.After(3 * time.Second):
		t.Fatal("Telegram did not accept the first response")
	}
	stop()
	select {
	case <-done:
		t.Fatal("polling stopped before the in-flight update completed")
	case <-time.After(50 * time.Millisecond):
	}
	unblock.Do(func() { close(release) })
	select {
	case <-done:
	case <-time.After(6 * time.Second):
		t.Fatal("shutdown did not finish")
	}
	if offset.Load() != 42 || ackTimeout.Load() != 0 {
		t.Fatalf("missing final acknowledgment: offset=%d timeout=%d", offset.Load(), ackTimeout.Load())
	}
	// Remove the shutdown acknowledgment notification before verifying the restart.
	<-polling
	stop, done = start()
	select {
	case <-polling:
	case <-time.After(3 * time.Second):
		t.Fatal("restarted poller did not contact Telegram")
	}
	stop()
	<-done
	if sends.Load() != 1 {
		t.Fatalf("an acknowledged update was replayed: %d responses", sends.Load())
	}
}

func TestGetMeHonorsRateLimitAndStopsOnRejection(t *testing.T) {
	for _, tc := range []struct {
		name             string
		status, attempts int
	}{
		{"rate limit", http.StatusTooManyRequests, 2}, {"unauthorized", http.StatusUnauthorized, 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var attempts atomic.Int32
			requests := make(chan time.Time, 3)
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				requests <- time.Now()
				if attempts.Add(1) == 1 {
					w.WriteHeader(tc.status)
					if tc.status == http.StatusTooManyRequests {
						_, _ = io.WriteString(w, `{"ok":false,"error_code":429,"parameters":{"retry_after":2}}`)
					}
					return
				}
				_, _ = io.WriteString(w, `{"ok":true,"result":{"id":1,"username":"testbot"}}`)
			}))
			defer server.Close()
			api := API{Base: server.URL, Token: "test", HTTP: server.Client()}
			ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
			defer cancel()
			_, err := api.Me(ctx)
			if got := int(attempts.Load()); got != tc.attempts {
				t.Fatalf("getMe attempts: %d", got)
			}
			if tc.attempts == 1 {
				if !errors.Is(err, errRejected) {
					t.Fatalf("expected permanent rejection, got %v", err)
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			first, second := <-requests, <-requests
			if second.Sub(first) < 2*time.Second {
				t.Fatalf("retried before retry_after: %v", second.Sub(first))
			}
		})
	}
}
