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

const (
	requestTimeout  = 35 * time.Second
	requestDeadline = 45 * time.Second
	estimateTokens  = 4096
	toolTokens      = 1536
)

func (c Client) Complete(ctx context.Context, system, request string, schema json.RawMessage) (string, error) {
	return c.CompleteWithTokens(ctx, system, request, schema, estimateTokens)
}
func (c Client) CompleteWithTokens(ctx context.Context, system, request string, schema json.RawMessage, maxTokens int) (string, error) {
	if err := Admit(ctx); err != nil {
		return "", err
	}
	ctx, cancel := context.WithTimeout(ctx, requestDeadline)
	defer cancel()
	messages := []map[string]any{{"role": "system", "content": c.clean(system)}, {"role": "user", "content": c.cleanJSON(request)}}
	payload := map[string]any{"model": c.clean(c.Model), "messages": messages, "max_tokens": maxTokens,
		"response_format": map[string]any{"type": "json_schema", "json_schema": map[string]any{"name": "repair_estimate", "strict": true, "schema": schema}}}
	reply, status, data, err := c.chat(ctx, payload)
	if status == 400 {
		var output struct {
			Error struct{ Param, Message string }
		}
		_ = json.Unmarshal(data, &output)
		if output.Error.Param == "response_format" || strings.Contains(strings.ToLower(output.Error.Message), "json_schema") {
			messages[0]["content"] = c.clean(system) + "\nJSON schema: " + string(schema)
			payload["response_format"] = map[string]string{"type": "json_object"}
			reply, _, _, err = c.chat(ctx, payload)
		}
	}
	if err != nil || reply.Content == nil || *reply.Content == "" {
		return "", unavailable
	}
	return *reply.Content, nil
}

type toolReply struct {
	Content *string           `json:"content"`
	Calls   []json.RawMessage `json:"tool_calls"`
}

// ToolTurn keeps nested JSON arguments and observations intact when redacting content.
func (c Client) ToolTurn(ctx context.Context, messages, tools any) (*string, []json.RawMessage, error) {
	if err := Admit(ctx); err != nil {
		return nil, nil, err
	}
	data, err := json.Marshal(messages)
	if err != nil {
		return nil, nil, err
	}
	var transcript []map[string]any
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.UseNumber()
	if err = decoder.Decode(&transcript); err != nil {
		return nil, nil, err
	}
	for _, message := range transcript {
		c.scrubTranscriptValue(message, false)
	}
	ctx, cancel := context.WithTimeout(ctx, requestDeadline)
	defer cancel()
	reply, _, _, err := c.chat(ctx, map[string]any{"model": c.clean(c.Model), "messages": transcript,
		"tools": tools, "tool_choice": "auto", "max_tokens": toolTokens})
	return reply.Content, reply.Calls, err
}
func (c Client) scrubTranscriptValue(value any, structured bool) any {
	switch v := value.(type) {
	case string:
		if structured {
			return c.cleanJSON(v)
		}
		return c.clean(v)
	case map[string]any:
		isTool := v["role"] == "tool"
		for key, child := range v {
			v[key] = c.scrubTranscriptValue(child, key == "arguments" || (key == "content" && isTool))
		}
	case []any:
		for i, child := range v {
			v[i] = c.scrubTranscriptValue(child, false)
		}
	}
	return value
}

func (c Client) chat(ctx context.Context, payload map[string]any) (toolReply, int, []byte, error) {
	if c.Base == "" {
		c.Base = DefaultBase
	}
	body, err := json.Marshal(payload)
	if err != nil {
		return toolReply{}, 0, nil, err
	}
	for attempt := range 2 {
		request, cancel := context.WithTimeout(ctx, requestTimeout)
		status, data, err := c.request(request, body)
		cancel()
		if err == nil && status >= 200 && status < 300 {
			var output struct{ Choices []struct{ Message toolReply } }
			if json.Unmarshal(data, &output) == nil && len(output.Choices) > 0 {
				return output.Choices[0].Message, status, nil, nil
			}
			return toolReply{}, status, nil, unavailable
		}
		if attempt != 0 || ctx.Err() != nil || err == nil && status != 408 && status != 409 && status != 429 && status < 500 {
			return toolReply{}, status, data, unavailable
		}
		timer := time.NewTimer(500 * time.Millisecond)
		select {
		case <-ctx.Done():
			timer.Stop()
			return toolReply{}, status, nil, unavailable
		case <-timer.C:
		}
	}
	return toolReply{}, 0, nil, unavailable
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
