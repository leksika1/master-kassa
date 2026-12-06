package llm

import (
	"context"
	"encoding/json"
	"path/filepath"
	"strings"
	"testing"

	"github.com/leksika1/master-kassa/go/internal/codifier"
)

type completion func(context.Context, string, string, json.RawMessage) (string, error)

func (f completion) Complete(ctx context.Context, prompt, request string, schema json.RawMessage) (string, error) {
	return f(ctx, prompt, request, schema)
}
func TestEstimateParserTrustBoundary(t *testing.T) {
	catalog, err := codifier.Load(filepath.Join("..", "..", "..", "codifiers", "auto_service.yaml"))
	if err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		name, reply string
		valid       bool
	}{
		{"valid", `{"items":[{"code":"OIL_CHANGE","quantity":1,"source_phrase":"замена масла","confidence":1}],"unmatched":[]}`, true},
		{"unmatched", `{"items":[],"unmatched":["другая работа"]}`, true},
		{"missing evidence", `{"items":[{"code":"OIL_CHANGE","quantity":1,"source_phrase":"другая работа","confidence":1}],"unmatched":[]}`, false},
		{"unexpected price", `{"items":[{"code":"OIL_CHANGE","quantity":1,"source_phrase":"замена масла","confidence":1,"price":1}],"unmatched":[]}`, false},
		{"unknown code", `{"items":[{"code":"MISSING","quantity":1,"source_phrase":"замена масла","confidence":1}],"unmatched":[]}`, false},
		{"quantity precision", `{"items":[{"code":"OIL_CHANGE","quantity":0.0001,"source_phrase":"замена масла","confidence":1}],"unmatched":[]}`, false},
		{"out of range exponent", `{"items":[{"code":"OIL_CHANGE","quantity":1e-2147483647,"source_phrase":"замена масла","confidence":1}],"unmatched":[]}`, false},
		{"negative confidence", `{"items":[{"code":"OIL_CHANGE","quantity":1,"source_phrase":"замена масла","confidence":-0.1}],"unmatched":[]}`, false},
		{"missing fields", `{"items":[]}`, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			parser := Parser{Client: completion(func(_ context.Context, _, request string, _ json.RawMessage) (string, error) {
				if strings.Contains(request, `"price"`) || strings.Contains(request, catalog.Diagnostics.Code) {
					t.Fatal("sent fiscal or diagnostic data")
				}
				return tc.reply, nil
			})}
			if _, err := parser.Parse(t.Context(), "замена масла", catalog); (err == nil) != tc.valid {
				t.Fatalf("unexpected result: %v", err)
			}
		})
	}
}
