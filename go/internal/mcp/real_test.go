package mcp

import (
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	sdk "github.com/modelcontextprotocol/go-sdk/mcp"
)

func TestArgumentsFollowToolSnapshot(t *testing.T) {
	args, err := LoadArguments(filepath.Join("..", "..", "..", "docs", "mcp_write_contract.json"))
	if err != nil {
		t.Fatal(err)
	}
	result := args.Build("create_payment", Object{"metadata": Object{}, "capture": true, "confirmation": Object{}, "description": "order", "save_payment_method": "optional"})
	if len(result) != 2 || result["save_payment_method"] != "optional" {
		t.Fatalf("unexpected argument map: %v", result)
	}
}

func TestRealStreamableAndSSE(t *testing.T) {
	for _, legacy := range []bool{false, true} {
		name := "streamable"
		if legacy {
			name = "sse"
		}
		t.Run(name, func(t *testing.T) {
			const token = "fixture-mcp-token"
			var calls atomic.Int32
			s := sdk.NewServer(&sdk.Implementation{Name: "test", Version: "1"}, nil)
			s.AddTool(&sdk.Tool{Name: "get_payment", InputSchema: map[string]any{"type": "object"}},
				func(_ context.Context, _ *sdk.CallToolRequest) (*sdk.CallToolResult, error) {
					calls.Add(1)
					return &sdk.CallToolResult{StructuredContent: map[string]any{"key": token, "nested": []any{"prefix " + token}}}, nil
				})
			var h http.Handler = sdk.NewStreamableHTTPHandler(func(*http.Request) *sdk.Server { return s }, nil)
			if legacy {
				h = sdk.NewSSEHandler(func(*http.Request) *sdk.Server { return s }, nil)
			}
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Header.Get("Authorization") != "Bearer "+token {
					w.WriteHeader(http.StatusUnauthorized)
					return
				}
				if legacy && r.Method == http.MethodPost && r.URL.RawQuery == "" {
					w.WriteHeader(http.StatusMethodNotAllowed)
					return
				}
				h.ServeHTTP(w, r)
			}))
			t.Cleanup(server.Close)
			client, err := NewReal(server.URL, token, 2*time.Second, 1)
			if err != nil {
				t.Fatal(err)
			}
			result, err := client.Request(t.Context(), "get_payment", Object{"id": "test"})
			if err != nil {
				t.Fatal(err)
			}
			if result["key"] != "[redacted]" || result["nested"].([]any)[0] != "prefix [redacted]" || calls.Load() != 1 {
				t.Fatalf("unexpected response: %v", result)
			}
		})
	}
}

func TestRealWriteNotSentOnInitializationFailure(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost {
			body, _ := io.ReadAll(r.Body)
			if strings.Contains(string(body), "tools/call") {
				t.Error("write invoked before session initialization")
			}
		}
		w.WriteHeader(http.StatusServiceUnavailable)
	}))
	t.Cleanup(server.Close)
	client, err := NewReal(server.URL, "fixture", time.Second, 3)
	if err != nil {
		t.Fatal(err)
	}
	if _, err = client.Request(t.Context(), "create_payment", Object{}); !errors.Is(err, ErrNotSent) {
		t.Fatalf("expected MCPNotSent: %v", err)
	}
}

func TestRealReadRetriesAndToolDiscovery(t *testing.T) {
	const token = "fixture-mcp-token"
	var reads, writes atomic.Int32
	server := sdk.NewServer(&sdk.Implementation{Name: "test", Version: "1"}, &sdk.ServerOptions{PageSize: 1})
	for _, name := range []string{"get_payment", "create_payment"} {
		server.AddTool(&sdk.Tool{Name: name, Description: token, InputSchema: map[string]any{"type": "object"}},
			func(_ context.Context, _ *sdk.CallToolRequest) (*sdk.CallToolResult, error) {
				if name == "create_payment" {
					writes.Add(1)
					return &sdk.CallToolResult{IsError: true}, nil
				}
				if reads.Add(1) == 1 {
					return &sdk.CallToolResult{IsError: true}, nil
				}
				return &sdk.CallToolResult{Content: []sdk.Content{&sdk.TextContent{Text: `{"id":"ok"}`}}}, nil
			})
	}
	httpServer := httptest.NewServer(sdk.NewStreamableHTTPHandler(func(*http.Request) *sdk.Server { return server }, nil))
	t.Cleanup(httpServer.Close)
	client, err := NewReal(httpServer.URL, token, 2*time.Second, 3)
	if err != nil {
		t.Fatal(err)
	}
	discovery, err := client.ListTools(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	tools := discovery["tools"].([]any)
	if len(tools) != 2 || tools[1].(map[string]any)["description"] != "[redacted]" {
		t.Fatalf("unexpected discovery response: %v", discovery)
	}
	result, err := client.Request(t.Context(), "get_payment", Object{})
	if err != nil || result["id"] != "ok" || reads.Load() != 2 {
		t.Fatalf("read retry: %v / %v", result, err)
	}
	if _, err = client.Request(t.Context(), "create_payment", Object{}); !errors.Is(err, ErrUnavailable) || writes.Load() != 1 {
		t.Fatalf("write was repeated or misclassified: %v / %d", err, writes.Load())
	}
}
