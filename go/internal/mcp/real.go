package mcp

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"net/url"
	"strings"
	"sync/atomic"
	"time"

	"github.com/leksika1/master-kassa/go/internal/config"
	"github.com/leksika1/master-kassa/go/internal/db"
	sdk "github.com/modelcontextprotocol/go-sdk/mcp"
)

type Real struct {
	endpoint, token string
	timeout         time.Duration
	attempts        int
	sse             atomic.Bool
	http            *http.Client
}

func NewReal(endpoint, token string, timeout time.Duration, attempts int) (*Real, error) {
	if strings.TrimSpace(token) == "" {
		return nil, errors.New("YOOKASSA_MCP_TOKEN is required")
	}
	u, err := url.Parse(endpoint)
	if err != nil || u.Host == "" || (u.Scheme != "http" && u.Scheme != "https") || u.User != nil {
		return nil, errors.New("invalid MCP_URL")
	}
	client := config.HTTPClient("", 0)
	client.Transport = authorization{base: client.Transport, origin: u, token: token}
	return &Real{endpoint: endpoint, token: token, timeout: timeout, attempts: attempts, http: client}, nil
}

type authorization struct {
	base   http.RoundTripper
	origin *url.URL
	token  string
}

func (a authorization) RoundTrip(r *http.Request) (*http.Response, error) {
	if r.URL.Scheme != a.origin.Scheme || !strings.EqualFold(r.URL.Host, a.origin.Host) {
		return nil, ErrUnavailable
	}
	req := r.Clone(r.Context())
	req.Header.Set("Authorization", "Bearer "+a.token)
	return a.base.RoundTrip(req)
}

func (r *Real) Request(ctx context.Context, tool string, args Object) (Object, error) {
	attempts := 1
	if IsRead(tool) {
		attempts = r.attempts
	}
	for i := 0; i < attempts; i++ {
		value, invoked, err := r.call(ctx, tool, args)
		if err == nil {
			return value, nil
		}
		if !IsRead(tool) && !invoked {
			return nil, ErrNotSent
		}
		if i+1 < attempts {
			timer := time.NewTimer(min(250*time.Millisecond<<i, 2*time.Second))
			select {
			case <-ctx.Done():
				timer.Stop()
				return nil, ErrUnavailable
			case <-timer.C:
			}
		}
	}
	return nil, ErrUnavailable
}

func (r *Real) call(ctx context.Context, tool string, args Object) (Object, bool, error) {
	session := r.connect(ctx, !IsRead(tool))
	if session == nil {
		return nil, false, ErrUnavailable
	}
	defer session.Close()
	callCtx, stop := context.WithTimeout(ctx, r.timeout)
	defer stop()
	result, err := session.CallTool(callCtx, &sdk.CallToolParams{Name: tool, Arguments: args})
	if err != nil || result == nil || result.IsError {
		return nil, true, ErrUnavailable
	}
	payload, ok := result.StructuredContent.(map[string]any)
	raw, rawJSON := result.StructuredContent.(json.RawMessage)
	if result.StructuredContent == nil || rawJSON && bytes.Equal(bytes.TrimSpace(raw), []byte("null")) {
		for _, part := range result.Content {
			if text, okText := part.(*sdk.TextContent); okText {
				var candidate Object
				if db.Decode([]byte(text.Text), &candidate) == nil && candidate != nil {
					payload, ok = candidate, true
					break
				}
			}
		}
	}
	if !ok || payload == nil {
		return nil, true, ErrResponse
	}
	return scrub(payload, r.token).(map[string]any), true, nil
}

func (r *Real) connect(ctx context.Context, write bool) *sdk.ClientSession {
	preferSSE := r.sse.Load()
	for _, sse := range []bool{preferSSE, !preferSSE} {
		if ctx.Err() != nil {
			break
		}
		sessionCtx, cancel := context.WithTimeout(ctx, r.timeout)
		client := sdk.NewClient(&sdk.Implementation{Name: "master-kassa", Version: "1.0.0"}, &sdk.ClientOptions{
			Logger: slog.New(slog.NewTextHandler(io.Discard, nil)),
		})
		if write {
			// A fresh session serves a single write, even if the SDK negotiates
			// a protocol version with automatic tool-header refresh and retry.
			var called atomic.Bool
			client.AddSendingMiddleware(func(next sdk.MethodHandler) sdk.MethodHandler {
				return func(ctx context.Context, method string, req sdk.Request) (sdk.Result, error) {
					if method == "tools/call" && called.Swap(true) {
						return nil, ErrUnavailable
					}
					return next(ctx, method, req)
				}
			})
		}
		var transport sdk.Transport
		version := "2025-03-26"
		if sse {
			transport = &sdk.SSEClientTransport{Endpoint: r.endpoint, HTTPClient: r.http}
			version = "2024-11-05"
		} else {
			transport = &sdk.StreamableClientTransport{Endpoint: r.endpoint, HTTPClient: r.http, MaxRetries: -1, DisableStandaloneSSE: true}
		}
		session, err := client.Connect(sessionCtx, transport, &sdk.ClientSessionOptions{ProtocolVersion: version})
		cancel()
		if err != nil {
			continue
		}
		r.sse.Store(sse)
		return session
	}
	return nil
}

func (r *Real) ListTools(ctx context.Context) (Object, error) {
	session := r.connect(ctx, false)
	if session == nil {
		return nil, ErrUnavailable
	}
	defer session.Close()
	callCtx, stop := context.WithTimeout(ctx, r.timeout)
	defer stop()
	tools := []*sdk.Tool{}
	seen := map[string]bool{}
	params := &sdk.ListToolsParams{}
	for {
		page, err := session.ListTools(callCtx, params)
		if err != nil {
			return nil, ErrUnavailable
		}
		tools = append(tools, page.Tools...)
		if page.NextCursor == "" {
			payload, err := clone(Object{"tools": tools})
			if err != nil {
				return nil, ErrResponse
			}
			return scrub(payload, r.token).(map[string]any), nil
		}
		if seen[page.NextCursor] {
			return nil, ErrResponse
		}
		seen[page.NextCursor] = true
		params.Cursor = page.NextCursor
	}
}

func scrub(value any, token string) any {
	switch v := value.(type) {
	case string:
		return strings.ReplaceAll(v, token, "[redacted]")
	case map[string]any:
		safe := make(Object, len(v))
		for key, item := range v {
			safe[strings.ReplaceAll(key, token, "[redacted]")] = scrub(item, token)
		}
		return safe
	case []any:
		safe := make([]any, len(v))
		for i, item := range v {
			safe[i] = scrub(item, token)
		}
		return safe
	default:
		return v
	}
}

func clone(value Object) (Object, error) {
	data, err := json.Marshal(value)
	if err != nil {
		return nil, err
	}
	var out Object
	err = db.Decode(data, &out)
	return out, err
}
