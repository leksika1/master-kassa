package llm

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strings"
	"time"
)

const DefaultBase = "https://api.openai.com/v1"

var unavailable = errors.New("Estimate provider unavailable")

type Client struct {
	HTTP                     *http.Client
	Base, Key, Model, Redact string
}

func (c Client) Complete(ctx context.Context, system, request string, schema json.RawMessage) (string, error) {
	if c.Base == "" {
		c.Base = DefaultBase
	}
	clean := func(s string) string {
		if c.Redact == "" {
			return s
		}
		return strings.ReplaceAll(s, c.Redact, "[redacted]")
	}
	// Clean the transcript and catalog before JSON escapes can obscure the token.
	if c.Redact != "" {
		var value struct {
			Transcript string         `json:"transcript"`
			Catalog    []catalogEntry `json:"catalog"`
		}
		if json.Unmarshal([]byte(request), &value) == nil {
			value.Transcript = clean(value.Transcript)
			for i := range value.Catalog {
				item := &value.Catalog[i]
				item.Code, item.Name, item.Unit = clean(item.Code), clean(item.Name), clean(item.Unit)
				for j := range item.Synonyms {
					item.Synonyms[j] = clean(item.Synonyms[j])
				}
			}
			data, _ := json.Marshal(value)
			request = string(data)
		}
	}
	messages := []map[string]string{{"role": "system", "content": clean(system)}, {"role": "user", "content": clean(request)}}
	payload := map[string]any{"model": clean(c.Model), "messages": messages, "response_format": map[string]any{
		"type": "json_schema", "json_schema": map[string]any{"name": "repair_estimate", "strict": true, "schema": schema},
	}}
	text, fallback := c.complete(ctx, payload)
	if fallback {
		messages[0]["content"] += "\nJSON schema: " + clean(string(schema))
		payload["response_format"] = map[string]string{"type": "json_object"}
		text, _ = c.complete(ctx, payload)
	}
	if text == "" {
		return "", unavailable
	}
	return text, nil
}

func (c Client) complete(ctx context.Context, payload map[string]any) (string, bool) {
	body, err := json.Marshal(payload)
	if err != nil {
		return "", false
	}
	for attempt := range 2 {
		status, data, err := c.request(ctx, body)
		if err == nil && status >= 200 && status < 300 {
			var output struct {
				Choices []struct{ Message struct{ Content string } }
			}
			if json.Unmarshal(data, &output) == nil && len(output.Choices) > 0 {
				return output.Choices[0].Message.Content, false
			}
			return "", false
		}
		if status == 400 {
			var output struct {
				Error struct{ Param, Message string }
			}
			_ = json.Unmarshal(data, &output)
			return "", output.Error.Param == "response_format" || strings.Contains(strings.ToLower(output.Error.Message), "json_schema")
		}
		if attempt != 0 || ctx.Err() != nil || err == nil && status != 408 && status != 409 && status != 429 && status < 500 {
			return "", false
		}
		timer := time.NewTimer(500 * time.Millisecond)
		select {
		case <-ctx.Done():
			timer.Stop()
			return "", false
		case <-timer.C:
		}
	}
	return "", false
}

func (c Client) request(ctx context.Context, data []byte) (int, []byte, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, strings.TrimRight(c.Base, "/")+"/chat/completions", bytes.NewReader(data))
	if err != nil {
		return 0, nil, err
	}
	req.Header.Set("Authorization", "Bearer "+c.Key)
	req.Header.Set("Content-Type", "application/json")
	resp, err := c.HTTP.Do(req)
	if err != nil {
		return 0, nil, err
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(io.LimitReader(resp.Body, 4<<20))
	return resp.StatusCode, body, err
}
