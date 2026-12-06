package ownerqa

import (
	"context"
	"encoding/json"
	"errors"
	"reflect"
	"strings"
	"testing"
)

const novemberArgs = `"start":"2026-11-01","end":"2026-12-01"`
const decemberArgs = `"start":"2026-12-01","end":"2027-01-01"`

func receiptPage() Page {
	return Page{Items: []map[string]any{
		{"id": "c1", "type": "payment", "payment_id": "p-diagnostic", "status": "canceled", "customer": "PRIVATE"},
		{"id": "c2", "type": "refund", "refund_id": "r-good", "status": "pending"},
		{"id": "c3", "type": "payment", "payment_id": "p-second", "status": "succeeded"},
		{"id": "c4", "type": "payment", "payment_id": "foreign", "status": "canceled"},
		{"id": "c5", "type": "payment", "payment_id": "p-extra", "status": "canceled", "created_at": "2026-11-25T12:00:00Z"},
	}}
}

func TestOwnerQuestions(t *testing.T) {
	for _, tc := range []struct {
		question, tool, args, metric, path string
		expect                             any
	}{
		{"какие допработы клиенты отклонили за неделю?", "extra_work", `{"start":"2026-11-29","end":"2026-12-06","status":"declined"}`,
			"summary", "count", float64(1)},
		{"сколько принесли допработы за ноябрь?", "revenue", `{` + novemberArgs + `,"purpose":"extra"}`,
			"reconciliation_total_and_count", "by_time.reconciliation.total_rub", "3456.78"},
		{"кто не оплатил больше 3 дней?", "unpaid", `{"older_than_days":3}`,
			"debtors_and_link_statuses", "total_rub", "6500.00"},
		{"за что возвращали деньги в этом месяце?", "refunds_by_reason", `{` + decemberArgs + `}`,
			"summary", "total_rub", "300.00"},
		{"какой средний чек по диагностике?", "revenue", `{` + decemberArgs + `,"purpose":"diagnostics"}`,
			"reconciliation_average_check", "by_time.reconciliation.average_check_rub", "1900.00"},
		{"сколько чеков не пробилось?", "get_receipts", `{` + decemberArgs + `}`,
			"summary", "problem_count", float64(2)},
		{"Были ли напоминания?", "unpaid_reminders", `{` + decemberArgs + `}`,
			"summary", "client_reminders", float64(1)},
	} {
		t.Run(tc.tool+"/"+tc.metric, func(t *testing.T) {
			store := seedStore()
			reader := testReader{page: func(string, map[string]any) (Page, error) { return receiptPage(), nil }}
			id := "m1." + tc.metric
			chat := &scriptLLM{turns: []Turn{call(tc.tool, tc.args), say(`{"metrics":["` + id + `"]}`)}}
			answer, err := service(store, reader, chat, nil, nil).Answer(t.Context(), ownerID, tc.question)
			check(t, err)
			trail := chat.history[1]
			includes(t, *trail[0].Content, "Сегодня 2026-12-05 по Москве.")
			if *trail[1].Content != tc.question || trail[len(trail)-1].ToolCallID != "call-1" {
				t.Fatalf("unexpected chat messages: %+v", trail)
			}
			var payload struct {
				Data    map[string]any
				Metrics map[string]string
			}
			check(t, json.Unmarshal([]byte(*trail[len(trail)-1].Content), &payload))
			var fact any = payload.Data
			for _, segment := range strings.Split(tc.path, ".") {
				fact = fact.(map[string]any)[segment]
			}
			if fact != tc.expect || answer == "" || answer != payload.Metrics[id] {
				t.Fatalf("fact=%v answer=%q metrics=%v", fact, answer, payload.Metrics)
			}
			if !reflect.DeepEqual(store.audit, []AuditEvent{{Tool: tc.tool, Allowed: true, Reason: "owner_analytics"}}) {
				t.Fatal(store.audit)
			}
			if len(toolSchemas) != 14 || !json.Valid(chat.schema) {
				t.Fatal("missing read tools")
			}
		})
	}
}

func TestAgentFallbackToDeterministicReport(t *testing.T) {
	for _, invented := range []string{
		"Долг Бориса — 2 ₽.", "Выручка 3,456 ₽.", "Выручка 3456,78 тыс. ₽.", "Выросло на 1%.",
		`{"metrics":["m1.unknown"]}`, `{"metrics":["m1.total_debt"],"text":"Долг 1 ₽"}`,
		`{"metrics":["m1.total_debt","m1.total_debt"]}`, `{"metrics":["m1.total_debt"],"metrics":["m1.total_debt"]}`,
		`{"metrics":["m1.total_debt"]} {}`, `{"metrics":[null]}`, "",
	} {
		t.Run(invented, func(t *testing.T) {
			chat := &scriptLLM{turns: []Turn{call("unpaid", `{"older_than_days":3}`), say(invented)}}
			qa := service(seedStore(), nil, chat, nil, nil)
			got, err := qa.Answer(t.Context(), ownerID, "Какой долг?")
			check(t, err)
			want, err := qa.Unpaid(t.Context(), ownerID)
			check(t, err)
			if got != want {
				t.Errorf("got %q, want %q", got, want)
			}
			includes(t, got, "Заказ №2 · Борис · 6500,00 ₽")
		})
	}
}

func TestAgentRefusesWritesAndAuditsWithoutLoggingToolName(t *testing.T) {
	for _, name := range []string{"create_payment", "create_invoice", "create_refund", "sql"} {
		t.Run(name, func(t *testing.T) {
			store := seedStore()
			chat := &scriptLLM{turns: []Turn{call(name, `{"amount":500}`), say("Готово")}}
			answer, err := service(store, testReader{}, chat, nil, nil).Answer(t.Context(), ownerID, "Сделай возврат")
			check(t, err)
			if answer != readOnly || len(store.audit) != 1 ||
				store.audit[0] != (AuditEvent{Tool: "owner_qa_tool", Reason: "read_tool_not_allowed"}) {
				t.Fatalf("%q, %+v", answer, store.audit)
			}
			includes(t, *chat.history[1][3].Content, "Запрещено")
			if _, ok := toolSchemas[name]; ok {
				t.Fatalf("exposed %q", name)
			}
		})
	}
}

func TestAgentInvalidFiltersAndProviderFailure(t *testing.T) {
	store := seedStore()
	reader := testReader{page: func(string, map[string]any) (Page, error) {
		return Page{}, errors.New("PRIVATE upstream info")
	}}
	chat := &scriptLLM{turns: []Turn{
		call("get_receipts", `{`+decemberArgs+`,"cursor":"forced"}`),
		call("get_receipts", `{`+decemberArgs+`}`),
		say("0 чеков"),
	}}
	ans, err := service(store, reader, chat, nil, nil).Answer(t.Context(), ownerID, "Чеки")
	check(t, err)
	if ans != noData || len(store.audit) != 2 || store.audit[0].Allowed || !store.audit[1].Allowed {
		t.Fatalf("%q, %+v", ans, store.audit)
	}
	includes(t, *chat.history[2][3].Content, "Неверные параметры")
	last := *chat.history[2][5].Content
	includes(t, last, "Данные недоступны")
	if strings.Contains(last, "PRIVATE") {
		t.Fatal(last)
	}
}

func TestToolValidation(t *testing.T) {
	for _, tc := range []struct{ tool, args string }{
		{"unpaid", `{"older_than_days":true}`},
		{"unpaid", `{"older_than_days":"3"}`},
		{"unpaid", `{"older_than_days":3.0}`},
		{"unpaid", `{"older_than_days":3651}`},
		{"unpaid", `{"older_than_days":-1}`},
		{"work_orders", `{` + decemberArgs + `,"status":"canceled"}`},
		{"work_orders", `{"start":"2026-12-01","end":"2026-12-01"}`},
		{"work_orders", `{"start":"0001-01-01","end":"2026-12-01"}`},
		{"work_orders", `{"start":"20261201","end":"2027-01-01"}`},
		{"work_orders", `{"start":"2026-12-01T00","end":"2027-01-01"}`},
		{"work_orders", `{"start":"2026-01-01","end":"2037-01-01"}`},
		{"extra_work", `{` + decemberArgs + `,"status":null}`},
		{"get_receipts", `{` + decemberArgs + `,"payment_id":"p","refund_id":"r"}`},
		{"get_payment", `{"object_id":""}`},
		{"get_payment", `{"object_id":"` + strings.Repeat("ё", 129) + `"}`},
		{"get_payment", `{"object_id":"x"}` + strings.Repeat(" ", 4000)},
	} {
		if _, ok := parseParams(toolSchemas[tc.tool], tc.args); ok {
			t.Errorf("accepted %s %s", tc.tool, tc.args)
		}
	}
	for _, args := range []string{
		`{` + decemberArgs + `,"status":null}`,
		`{"start":"2026-12-01T00:00:00+03:00","end":"2027-01-01","status":"paid"}`,
		`{"start":1796083200000,"end":"2027-01-01"}`,
	} {
		if _, ok := parseParams(toolSchemas["work_orders"], args); !ok {
			t.Errorf("rejected %s", args)
		}
	}
}

func TestAgentLimitsAndNoData(t *testing.T) {
	turn := call("unpaid", `{"older_than_days":3}`)
	tooMany := Turn{Calls: make([]ToolCall, 13)}
	for i := range tooMany.Calls {
		tooMany.Calls[i] = turn.Calls[0]
	}
	for _, tc := range []struct {
		name             string
		turns            []Turn
		audits, requests int
		expected         string
	}{
		{"empty", []Turn{say("Нет неоплат")}, 0, 1, noData},
		{"call budget", []Turn{tooMany}, 0, 1, noData},
		{"turn budget", []Turn{turn, turn, turn, turn, turn, turn, say(`{"metrics":["m1.total_debt"]}`)}, 6, 6, "Борис"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			store := seedStore()
			chat := &scriptLLM{turns: tc.turns}
			ans, err := service(store, nil, chat, nil, nil).Answer(t.Context(), ownerID, "Вопрос")
			check(t, err)
			includes(t, ans, tc.expected)
			if len(store.audit) != tc.audits || len(chat.history) != tc.requests {
				t.Fatalf("%d audits, %d requests", len(store.audit), len(chat.history))
			}
			if strings.Count(ans, "Борис") > 1 {
				t.Fatal(ans)
			}
		})
	}
}

func TestOwnerAuthorization(t *testing.T) {
	chat := &scriptLLM{}
	qa := service(seedStore(), nil, chat, nil, nil)
	for _, command := range []func(context.Context, int64) (string, error){
		func(ctx context.Context, actor int64) (string, error) { return qa.Answer(ctx, actor, "Вопрос") },
		qa.Digest, qa.Unpaid,
	} {
		if _, err := command(t.Context(), 777); err != FlowError(ownerOnly) {
			t.Fatalf("got error %v", err)
		}
	}
	if len(chat.history) != 0 {
		t.Fatal("non-owner contacted chat")
	}
	for _, q := range []string{" \t", strings.Repeat("я", 4001)} {
		if _, err := qa.Answer(t.Context(), ownerID, q); err != FlowError(invalidQuestion) {
			t.Fatalf("got error %v", err)
		}
	}
	withoutLLM := service(seedStore(), nil, nil, nil, nil)
	answer, err := withoutLLM.Answer(t.Context(), ownerID, "Вопрос")
	check(t, err)
	if answer != questionsUnavailable {
		t.Fatal(answer)
	}
}
