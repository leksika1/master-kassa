package ownerqa

import (
	"bytes"
	"context"
	_ "embed"
	"encoding/json"
	"errors"
	"math"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"
)

//go:embed tool_schema.json
var toolSchema json.RawMessage

type toolSchemaEntry struct {
	Function struct {
		Name       string
		Parameters struct {
			Properties  map[string]property
			Required    []string
			Definitions map[string]property `json:"$defs"`
		}
	}
}

type property struct {
	Type      string
	Format    string
	Enum      []string
	Ref       string `json:"$ref"`
	AnyOf     []property
	MinLength int
	MaxLength int
	Minimum   int64
	Maximum   int64
}

var toolSchemas = func() map[string]toolSchemaEntry {
	var entries []toolSchemaEntry
	if err := json.Unmarshal(toolSchema, &entries); err != nil {
		panic(err)
	}
	out := make(map[string]toolSchemaEntry, len(entries))
	for _, entry := range entries {
		out[entry.Function.Name] = entry
	}
	return out
}()

type parameters struct {
	period Period
	days   int
	text   map[string]string
}

var toolDatePattern = regexp.MustCompile(
	`^[0-9]{4}-[0-9]{2}-[0-9]{2}(?:[Tt _][0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:[.,][0-9]+)?)?(?:[Zz]|[+-](?:[01][0-9]|2[0-3]):?[0-5][0-9])?)?$`,
)

var numericDatePattern = regexp.MustCompile(`^[+-]?[0-9]+(?:\.[0-9]+)?$`)

func toolDate(value any) (time.Time, bool) {
	input, isString := value.(string)
	if isString {
		if toolDatePattern.MatchString(input) {
			input = strings.NewReplacer("t", "T", "_", "T", "z", "Z").Replace(input)
			t, ok := parseISO(input, false)
			return dateIn(t, time.UTC), ok && timeOfDay(t) == 0
		}
		if !numericDatePattern.MatchString(input) {
			return time.Time{}, false
		}
	} else if n, ok := value.(json.Number); ok {
		input = string(n)
	} else {
		return time.Time{}, false
	}
	seconds, err := strconv.ParseFloat(input, 64)
	if math.Abs(seconds) > 20_000_000_000 {
		seconds /= 1000
	}
	if err != nil || math.Mod(seconds, 86400) != 0 || math.Abs(seconds) > 253402300799 {
		return time.Time{}, false
	}
	t := time.Unix(int64(seconds), 0).UTC()
	return t, t.Year() > 0 && t.Year() <= 9999
}

func (p property) matches(value any, definitions map[string]property) bool {
	if p.Ref != "" {
		return definitions[strings.TrimPrefix(p.Ref, "#/$defs/")].matches(value, definitions)
	}
	if len(p.AnyOf) > 0 {
		for _, option := range p.AnyOf {
			if option.matches(value, definitions) {
				return true
			}
		}
		return false
	}
	switch p.Type {
	case "null":
		return value == nil
	case "integer":
		n, ok := integer(value)
		return ok && n >= p.Minimum && n <= p.Maximum
	case "string":
		if p.Format == "date" {
			_, ok := toolDate(value)
			return ok
		}
		s, ok := value.(string)
		chars := utf8.RuneCountInString(s)
		return ok && (len(p.Enum) == 0 || slices.Contains(p.Enum, s)) &&
			chars >= p.MinLength && (p.MaxLength == 0 || chars <= p.MaxLength)
	default:
		return false
	}
}

func parseParams(schema toolSchemaEntry, args string) (parameters, bool) {
	if utf8.RuneCountInString(args) > 4000 || !json.Valid([]byte(args)) {
		return parameters{}, false
	}
	decoder := json.NewDecoder(strings.NewReader(args))
	decoder.UseNumber()
	var fields map[string]any
	if err := decoder.Decode(&fields); err != nil || fields == nil {
		return parameters{}, false
	}
	spec := schema.Function.Parameters
	for _, name := range spec.Required {
		if _, exists := fields[name]; !exists {
			return parameters{}, false
		}
	}
	p := parameters{text: make(map[string]string)}
	for name, value := range fields {
		rule, ok := spec.Properties[name]
		if !ok || !rule.matches(value, spec.Definitions) {
			return parameters{}, false
		}
		switch name {
		case "start":
			p.period.Start, _ = toolDate(value)
		case "end":
			p.period.End, _ = toolDate(value)
		case "older_than_days":
			n, _ := integer(value)
			p.days = int(n)
		default:
			p.text[name] = textValue(value)
		}
	}
	if _, period := fields["start"]; period && (p.period.Start.Year() < 1900 || !p.period.End.After(p.period.Start) ||
		p.period.End.After(p.period.Start.AddDate(0, 0, 3660))) {
		return parameters{}, false
	}
	return p, p.text["payment_id"] == "" || p.text["refund_id"] == ""
}

type ownerTools struct {
	analytics analytics
	provider  provider
	at        time.Time
}

func (t ownerTools) query(ctx context.Context, name string, p parameters) (report, error) {
	f := p.text
	switch name {
	case "work_orders":
		return t.analytics.workOrders(ctx, p.period, f["status"])
	case "extra_work":
		return t.analytics.extraWork(ctx, p.period, f["status"])
	case "consents":
		return t.analytics.consents(ctx, p.period, f["outcome"])
	case "unpaid":
		return t.analytics.unpaid(ctx, p.days, t.at)
	case "refunds_by_reason":
		return t.analytics.refundsByReason(ctx, p.period)
	case "revenue":
		return t.analytics.revenue(ctx, p.period, f["purpose"], f["group_by"], f["category"])
	case "voice_to_payment_link":
		return t.analytics.voiceToPaymentLink(ctx, p.period)
	case "unpaid_reminders":
		return t.analytics.unpaidReminders(ctx, p.period)
	case "get_payments_list":
		return t.provider.moneyList(ctx, ProviderPayment, p.period, f["status"], "")
	case "get_refunds_list":
		return t.provider.moneyList(ctx, ProviderRefund, p.period, f["status"], f["payment_id"])
	case "get_receipts":
		return t.provider.receipts(ctx, p.period, f["status"], f["payment_id"], f["refund_id"])
	case "get_payment":
		return t.provider.moneyObject(ctx, ProviderPayment, f["object_id"])
	case "get_refund":
		return t.provider.moneyObject(ctx, ProviderRefund, f["object_id"])
	case "get_invoice":
		return t.provider.moneyObject(ctx, ProviderInvoice, f["object_id"])
	default:
		return report{}, errInvalidData
	}
}

type toolError struct {
	message string
	denied  bool
}

func (e *toolError) Error() string { return e.message }

func (t ownerTools) run(ctx context.Context, name, arguments string, scopes ...questionScope) (report, error) {
	schema, ok := toolSchemas[name]
	if !ok {
		err := t.analytics.store.Audit(ctx, AuditEvent{Tool: "owner_qa_tool", Reason: "read_tool_not_allowed"})
		if err != nil {
			return report{}, err
		}
		return report{}, &toolError{"Запрещено. Доступны только инструменты чтения из списка.", true}
	}
	p, ok := parseParams(schema, arguments)
	if !ok || (name == "revenue" && !t.analytics.hasCategory(p.text["category"])) {
		err := t.analytics.store.Audit(ctx, AuditEvent{Tool: name, Reason: "invalid_analytics_filters"})
		if err != nil {
			return report{}, err
		}
		return report{}, &toolError{"Неверные параметры. Проверьте схему инструмента.", false}
	}
	if len(scopes) > 0 && !scopes[0].allows(name, p) {
		if err := t.analytics.store.Audit(ctx, AuditEvent{Tool: name, Reason: "report_scope_mismatch"}); err != nil {
			return report{}, err
		}
		return report{}, errScope
	}
	if err := t.analytics.store.Audit(ctx, AuditEvent{Tool: name, Allowed: true, Reason: "owner_analytics"}); err != nil {
		return report{}, err
	}
	result, err := t.query(ctx, name, p)
	if ctx.Err() != nil {
		return report{}, ctx.Err()
	}
	if errors.Is(err, errInvalidData) {
		return report{}, &toolError{"Данные недоступны для такого запроса.", false}
	}
	return result, err
}

func (a analytics) hasCategory(category string) bool {
	if category == "" {
		return true
	}
	for _, value := range a.categories {
		if value == category {
			return true
		}
	}
	return false
}
func encodePayload(payload any) (string, error) {
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(payload); err != nil {
		return "", err
	}
	return strings.TrimSuffix(buf.String(), "\n"), nil
}
