package llm

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestToolTurnRedactsCorrelatedIDs(t *testing.T) {
	const marker = "mock-mcp-marker-8f24"
	bodies := make(chan json.RawMessage, 2)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body json.RawMessage
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			http.Error(w, "bad JSON", 400)
			return
		}
		bodies <- body
		w.Header().Set("Content-Type", "application/json")
		if len(bodies) == 1 {
			_, _ = w.Write([]byte(`{"choices":[{"message":{"tool_calls":[{"id":"call-` + marker + `","type":"function","function":{"name":"get_order","arguments":"{}"}}]}}]}`))
			return
		}
		_, _ = w.Write([]byte(`{"choices":[{"message":{"content":"ok"}}]}`))
	}))
	defer server.Close()
	c := Client{HTTP: server.Client(), Base: server.URL, Model: "chat", Redact: marker}
	messages := []map[string]any{{"role": "user", "content": "Проверь заказ"}}
	_, calls, err := c.ToolTurn(t.Context(), messages, []any{})
	if err != nil || len(calls) != 1 {
		t.Fatalf("first turn: %v %v", calls, err)
	}
	var call struct{ ID string }
	if err := json.Unmarshal(calls[0], &call); err != nil {
		t.Fatal(err)
	}
	messages = append(messages, map[string]any{"role": "assistant", "tool_calls": calls},
		map[string]any{"role": "tool", "tool_call_id": call.ID, "content": "{}"})
	if _, _, err = c.ToolTurn(t.Context(), messages, []any{}); err != nil {
		t.Fatal(err)
	}
	<-bodies
	sent := <-bodies
	var decoded struct {
		Messages []struct {
			Calls  []struct{ ID string } `json:"tool_calls"`
			CallID string                `json:"tool_call_id"`
		}
	}
	if err = json.Unmarshal(sent, &decoded); err != nil {
		t.Fatal(err)
	}
	id := decoded.Messages[1].Calls[0].ID
	if bytes.Contains(sent, []byte(marker)) || id == "" || decoded.Messages[2].CallID != id {
		t.Fatalf("outgoing IDs were not redacted consistently: %s", sent)
	}
}
