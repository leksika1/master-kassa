package ownerqa

import (
	"bytes"
	"context"
	_ "embed"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"slices"
	"strings"
	"time"
	"unicode/utf8"
)

//go:embed owner_prompt.txt
var ownerPrompt string

const maxTurns = 6
const maxCalls = 12

const noData = "Не удалось получить данные для ответа. Уточните вопрос или период."
const readOnly = "В чате аналитики доступны только сведения о заказах и оплатах."

func renderMetrics(content string, metrics map[string]string) (string, bool) {
	if utf8.RuneCountInString(content) > 3700 {
		return "", false
	}
	decoder := json.NewDecoder(strings.NewReader(content))
	open, err := decoder.Token()
	if err != nil || open != json.Delim('{') {
		return "", false
	}
	key, err := decoder.Token()
	if err != nil || key != "metrics" {
		return "", false
	}
	var ids []string
	if err := decoder.Decode(&ids); err != nil || len(ids) < 1 || len(ids) > maxCalls {
		return "", false
	}
	end, err := decoder.Token()
	if err != nil || end != json.Delim('}') {
		return "", false
	}
	if _, err = decoder.Token(); err != io.EOF {
		return "", false
	}
	seen := make(map[string]bool)
	var lines []string
	for _, id := range ids {
		text, ok := metrics[id]
		if !ok || seen[id] {
			return "", false
		}
		seen[id] = true
		if !slices.Contains(lines, text) {
			lines = append(lines, text)
		}
	}
	return strings.Join(lines, "\n\n"), true
}

func ask(ctx context.Context, chat LLM, question string, today time.Time, tools ownerTools) (string, error) {
	system := strings.ReplaceAll(ownerPrompt, "{today}", today.Format(time.DateOnly))
	messages := []ChatMessage{{Role: "system", Content: &system}, {Role: "user", Content: &question}}
	schema := bytes.Clone(toolSchema)
	var summaries []string
	metrics := make(map[string]string)
	callCount, reportCount := 0, 0
	denied := false
	for range maxTurns {
		turn, err := chat.ToolTurn(ctx, slices.Clone(messages), schema)
		if ctx.Err() != nil {
			return "", ctx.Err()
		}
		if err != nil {
			break
		}
		var calls []ToolCall
		for _, call := range turn.Calls {
			if call.Type == "function" {
				calls = append(calls, call)
			}
		}
		if len(calls) == 0 {
			if !denied && turn.Content != nil {
				if answer, ok := renderMetrics(*turn.Content, metrics); ok {
					return answer, nil
				}
			}
			break
		}
		callCount += len(calls)
		if callCount > maxCalls {
			break
		}
		messages = append(messages, ChatMessage{Role: "assistant", ToolCalls: calls})
		for _, call := range calls {
			result, err := tools.run(ctx, call.Function.Name, call.Function.Arguments)
			var payload map[string]any
			if err != nil {
				var failure *toolError
				if !errors.As(err, &failure) {
					return "", err
				}
				denied = denied || failure.denied
				payload = map[string]any{"error": failure.message}
			} else {
				reportCount++
				if !slices.Contains(summaries, result.text) {
					summaries = append(summaries, result.text)
				}
				prefix := fmt.Sprintf("m%d.", reportCount)
				available := make(map[string]string)
				if len(result.metrics) == 0 {
					available[prefix+"summary"] = result.text
				}
				for name, value := range result.metrics {
					available[prefix+name] = value
				}
				for name, value := range available {
					metrics[name] = value
				}
				payload = map[string]any{"data": result.data, "metrics": available}
			}
			content, err := encodePayload(payload)
			if err != nil {
				return "", err
			}
			messages = append(messages, ChatMessage{Role: "tool", ToolCallID: call.ID, Content: &content})
		}
	}
	if denied {
		summaries = append([]string{readOnly}, summaries...)
	}
	return fallback(strings.Join(summaries, "\n\n"), noData), nil
}
