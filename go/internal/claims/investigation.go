package claims

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"
)

const maxTurns, maxCalls = 9, 20

var (
	errInvestigationUnavailable = errors.New("investigation did not return a usable proposal")
	errEvidence                 = errors.New("invalid claim evidence")
	moneyInText                 = regexp.MustCompile(`(?i)[₽$€]|\p{Nd}[\p{Nd}\s\p{Z}\x{85}.,]*(?:руб|rub(?:[^\p{L}\p{N}_]|$)|коп)`)
)

type proposal struct {
	Decision         string  `json:"decision"`
	PaymentRef       *int64  `json:"payment_ref"`
	LineIndexes      []int   `json:"line_indexes"`
	WarrantyCategory *string `json:"warranty_category"`
	OwnerText        string  `json:"owner_text"`
	ClientText       string  `json:"client_text"`
}

func parseProposal(content string) (proposal, bool) {
	var value proposal
	var data Fields
	if json.Unmarshal([]byte(content), &data) != nil {
		return value, false
	}
	for _, key := range []string{"decision", "payment_ref", "line_indexes", "warranty_category"} {
		if _, exists := data[key]; !exists {
			return value, false
		}
	}
	decoder := json.NewDecoder(bytes.NewReader(raw(data)))
	decoder.DisallowUnknownFields()
	if decoder.Decode(&value) != nil {
		return value, false
	}
	if _, ok := strictIndexes(data["line_indexes"]); !ok || len(value.LineIndexes) > 100 {
		return value, false
	}
	seen := make(map[int]bool, len(value.LineIndexes))
	for _, index := range value.LineIndexes {
		if seen[index] {
			return value, false
		}
		seen[index] = true
	}
	if value.Decision != refundFull && value.Decision != refundPartial && value.Decision != redo && value.Decision != reject {
		return value, false
	}
	if isRefund(value.Decision) != (value.PaymentRef != nil) ||
		(value.Decision == refundPartial) != (len(value.LineIndexes) > 0) {
		return value, false
	}
	if value.WarrantyCategory != nil {
		category := strings.TrimSpace(*value.WarrantyCategory)
		value.WarrantyCategory = &category
	}
	value.OwnerText = strings.TrimSpace(value.OwnerText)
	value.ClientText = strings.TrimSpace(value.ClientText)
	for _, explanation := range []string{value.OwnerText, value.ClientText} {
		if utf8.RuneCountInString(explanation) > 500 || moneyInText.MatchString(explanation) {
			return value, false
		}
	}
	return value, true
}

func strictIndexes(data json.RawMessage) ([]int, bool) {
	var nullable []*int
	if json.Unmarshal(data, &nullable) != nil || nullable == nil || slices.Contains(nullable, nil) {
		return nil, false
	}
	indexes := make([]int, 0, len(nullable))
	for _, index := range nullable {
		indexes = append(indexes, *index)
	}
	return indexes, true
}

func readTools() []Tool {
	makeTool := func(name, description string, payment bool) Tool {
		properties, required := Fields{}, []string{}
		if payment {
			properties["payment_ref"] = raw(map[string]string{"type": "integer"})
			required = append(required, "payment_ref")
		}
		return Tool{Type: "function", Function: ToolFunction{
			Name: name, Description: description, Parameters: fields(map[string]any{
				"type": "object", "properties": properties, "required": required, "additionalProperties": false,
			}),
		}}
	}
	return []Tool{
		makeTool("get_order", "Find the selected work order, dates and its payments and receipt lines.", false),
		makeTool("get_warranty", "Read the business warranty rules for this complaint.", false),
		makeTool("get_payment", "Read the live status and date of an order payment.", true),
		makeTool("get_refunds_list", "Read the next page of prior refunds for this payment.", true),
		makeTool("get_receipts", "Read the next page of receipt statuses for this payment.", true),
	}
}

type paymentEvidence struct {
	payment    Payment
	categories []*string
	warranties map[string]lineWarranty
}

type pageKey struct {
	name string
	ref  int64
}

type claimTools struct {
	service      *Service
	orderID      int64
	reportedAt   time.Time
	payments     map[int64]paymentEvidence
	orderRead    bool
	warrantyRead bool
	paymentReads map[int64]string
	cursors      map[pageKey][]string // Empty cursor at the end denotes an exhausted list.
}

func (s *Service) newTools(orderID int64, at time.Time) *claimTools {
	return &claimTools{
		service: s, orderID: orderID, reportedAt: at,
		payments: make(map[int64]paymentEvidence), paymentReads: make(map[int64]string),
		cursors: make(map[pageKey][]string),
	}
}

func (t *claimTools) audit(ctx context.Context, name string, allowed bool, reason string) error {
	switch name {
	case "get_order", "get_warranty", "get_payment", "get_refunds_list", "get_receipts",
		"create_payment", "create_invoice", "create_refund":
	default:
		name = "claim_tool"
	}
	return t.service.store.Transaction(ctx, func(tx Tx) error {
		return audit(tx, t.orderID, name, allowed, reason)
	})
}

func (t *claimTools) call(ctx context.Context, name, arguments string) (any, error) {
	switch name {
	case "get_order", "get_warranty", "get_payment", "get_refunds_list", "get_receipts":
	default:
		err := t.audit(ctx, name, false, "claim_tool_not_allowed")
		return map[string]string{"error": "Tool is not on the read-only allowlist."}, err
	}
	result, err := t.read(ctx, name, arguments)
	if err == nil {
		return result, t.audit(ctx, name, true, "claim_tool_read")
	}
	if auditErr := t.audit(ctx, name, false, "claim_tool_failed"); auditErr != nil {
		return nil, auditErr
	}
	if !errors.Is(err, errEvidence) && !errors.Is(err, errProvider) {
		return nil, err
	}
	return map[string]string{"error": "Read failed or arguments did not match the selected order."}, nil
}

func (t *claimTools) read(ctx context.Context, name, arguments string) (any, error) {
	var params Fields
	if json.Unmarshal([]byte(arguments), &params) != nil || params == nil {
		return nil, errEvidence
	}
	if name == "get_order" || name == "get_warranty" {
		if len(params) != 0 {
			return nil, errEvidence
		}
		if name == "get_warranty" {
			t.warrantyRead = true
			return t.service.catalog.Warranty, nil
		}
		var result any
		err := t.service.store.Transaction(ctx, func(tx Tx) error {
			order, err := tx.Order(t.orderID, false)
			if err == nil {
				result, err = t.loadOrder(tx, order)
			}
			return err
		})
		return result, err
	}
	ref := field[*int64](params, "payment_ref")
	if len(params) != 1 || ref == nil {
		return nil, errEvidence
	}
	evidence, found := t.payments[*ref]
	if !found {
		return nil, errEvidence
	}
	if name != "get_payment" {
		return t.readPage(ctx, name, *ref, evidence.payment.PaymentID)
	}
	row, err := t.service.mcp.GetPayment(ctx, t.orderID, evidence.payment.PaymentID)
	if err != nil {
		return nil, errProvider
	}
	amount, err := parseAmount(row["amount"])
	status := paymentStatus(field[string](row, "status"))
	id := field[string](row, "id")
	if err != nil || !validProviderID(id) || id != evidence.payment.PaymentID || amount != evidence.payment.Amount || status == "" {
		return nil, errProvider
	}
	t.paymentReads[*ref] = status
	return fields(map[string]any{"status": status, "created_at": row["created_at"], "captured_at": row["captured_at"]}), nil
}

func (t *claimTools) loadOrder(tx Tx, order *Order) (any, error) {
	if order == nil || order.ID != t.orderID || order.BusinessID != t.service.businessID {
		return nil, errEvidence
	}
	payments, err := tx.Payments(order.ID)
	if err != nil {
		return nil, err
	}
	completions, err := tx.ExtraCompletions(order.ID)
	if err != nil {
		return nil, err
	}
	slices.SortFunc(payments, func(a, b Payment) int { return compareIDs(a.ID, b.ID) })
	result := make([]Fields, 0, len(payments))
	for _, payment := range payments {
		if payment.PaymentID == "" {
			continue
		}
		lines, err := tx.EstimateLines(order.ID, payment.MasterApprovalID)
		if err != nil {
			return nil, err
		}
		evidence, row, err := t.describePayment(*order, payment, completions, lines)
		if err != nil {
			return nil, err
		}
		t.payments[payment.ID] = evidence
		result = append(result, row)
	}
	t.orderRead = true
	return fields(map[string]any{
		"order": order.ID, "status": order.Status, "created_at": isoDateTime(order.CreatedAt),
		"reported_at": isoDateTime(t.reportedAt), "payments": result,
	}), nil
}

func compareIDs(a, b int64) int {
	if a < b {
		return -1
	}
	if a > b {
		return 1
	}
	return 0
}

func (t *claimTools) describePayment(order Order, payment Payment, completions map[int64]time.Time, lines []EstimateLine) (paymentEvidence, Fields, error) {
	categories, err := receiptCategories(payment, lines, t.service.catalog)
	if err != nil {
		return paymentEvidence{}, nil, errEvidence
	}
	items, err := receiptItems(payment.Receipt)
	if err != nil {
		return paymentEvidence{}, nil, errEvidence
	}
	start := order.DoneAt
	switch payment.Purpose {
	case "diagnostics":
		start = order.DiagnosticsDoneAt
	case "extra":
		start = nil
		if completion, exists := completions[payment.MasterApprovalID]; exists {
			start = &completion
		}
	}
	var startLabel *string
	if start != nil {
		label := isoDateTime(*start)
		startLabel = &label
	}
	warranties := make(map[string]lineWarranty, len(items))
	receiptLines := make([]Fields, 0, len(items))
	for index, item := range items {
		var properties Fields
		if json.Unmarshal(item, &properties) != nil || properties == nil {
			return paymentEvidence{}, nil, errEvidence
		}
		var description *string
		if json.Unmarshal(properties["description"], &description) != nil || description == nil {
			return paymentEvidence{}, nil, errEvidence
		}
		category := categories[index]
		line := lineWarranty{Category: category, Start: startLabel, Description: *description}
		if category != nil {
			if rule, exists := t.service.catalog.Warranty[*category]; exists {
				line.Days = &rule.Days
				if start != nil {
					end := start.UTC().AddDate(0, 0, rule.Days)
					label := isoDateTime(end)
					within := !t.reportedAt.Before(*start) && !t.reportedAt.After(end)
					line.End, line.Within = &label, &within
				}
			}
		}
		warranties[strconv.Itoa(index)] = line
		var data Fields
		if err := json.Unmarshal(raw(line), &data); err != nil {
			return paymentEvidence{}, nil, err
		}
		data["index"] = raw(index)
		receiptLines = append(receiptLines, data)
	}
	evidence := paymentEvidence{payment: payment, categories: categories, warranties: warranties}
	return evidence, fields(map[string]any{
		"payment_ref": payment.ID, "purpose": payment.Purpose, "local_status": payment.Status,
		"charge_created_at": isoDateTime(payment.CreatedAt), "warranty_start": startLabel, "lines": receiptLines,
	}), nil
}

func (t *claimTools) readPage(ctx context.Context, name string, ref int64, paymentID string) (any, error) {
	key := pageKey{name, ref}
	cursors := t.cursors[key]
	filter := ListFilter{PaymentID: paymentID, Limit: 25}
	result := make([]Fields, 0)
	if len(cursors) != 0 {
		filter.Cursor = cursors[len(cursors)-1]
		if filter.Cursor == "" {
			return fields(map[string]any{"items": result, "has_more": false}), nil
		}
	}
	refunds := name == "get_refunds_list"
	read := t.service.mcp.ListReceipts
	preserve := []string{"status", "type", "registered_at"}
	if refunds {
		read = t.service.mcp.ListRefunds
		preserve = []string{"status", "amount", "created_at"}
	}
	data, err := read(ctx, t.orderID, filter)
	if err != nil {
		return nil, errProvider
	}
	rows, next, err := providerPage(data, refunds)
	if err != nil {
		return nil, err
	}
	for _, row := range rows {
		_, hasPayment := row["payment_id"]
		if (refunds || hasPayment) && field[string](row, "payment_id") != paymentID {
			return nil, errProvider
		}
		clean := make(Fields, len(preserve))
		for _, key := range preserve {
			if value, exists := row[key]; exists {
				clean[key] = value
			}
		}
		result = append(result, clean)
	}
	cursor := ""
	if next != nil {
		cursor = *next
		if cursor == "" || slices.Contains(cursors, cursor) {
			return nil, errProvider
		}
	}
	t.cursors[key] = append(cursors, cursor)
	return fields(map[string]any{"items": result, "has_more": next != nil}), nil
}

func (t *claimTools) examined(ref int64) bool {
	refunds := t.cursors[pageKey{"get_refunds_list", ref}]
	receipts := t.cursors[pageKey{"get_receipts", ref}]
	return t.paymentReads[ref] != "" && len(receipts) != 0 && len(refunds) != 0 && refunds[len(refunds)-1] == ""
}

func (t *claimTools) valid(value proposal) bool {
	if !t.orderRead || !t.warrantyRead {
		return false
	}
	hasPaymentRead := len(t.payments) == 0
	for ref := range t.payments {
		hasPaymentRead = hasPaymentRead || t.examined(ref)
	}
	if !hasPaymentRead {
		return false
	}
	category := value.WarrantyCategory
	if category != nil {
		if _, exists := t.service.catalog.Warranty[*category]; !exists {
			return false
		}
	}
	matchesCategory := func(value *string) bool {
		return value != nil && category != nil && *value == *category
	}
	if !isRefund(value.Decision) {
		if category == nil || len(t.payments) == 0 {
			return true
		}
		for _, evidence := range t.payments {
			if slices.ContainsFunc(evidence.categories, matchesCategory) {
				return true
			}
		}
		return false
	}
	ref := *value.PaymentRef
	evidence := t.payments[ref]
	if !t.examined(ref) || t.paymentReads[ref] != succeeded || category == nil || *category == "" {
		return false
	}
	if value.Decision == refundFull {
		return slices.ContainsFunc(evidence.categories, matchesCategory)
	}
	matched := false
	for _, index := range value.LineIndexes {
		if index < 0 || index >= len(evidence.categories) {
			return false
		}
		matched = matched || matchesCategory(evidence.categories[index])
	}
	return matched && len(value.LineIndexes) < len(evidence.categories)
}

func (s *Service) investigate(parent context.Context, complaint string, tools *claimTools) (*proposal, error) {
	if s.llm == nil {
		return nil, errInvestigationUnavailable
	}
	ctx, cancel := context.WithTimeout(parent, investigationDeadline)
	defer cancel()
	messages := []ChatMessage{{Role: "system", Content: investigatePrompt}, {Role: "user", Content: complaint}}
	callCount := 0
	for range maxTurns {
		reply, err := s.llm.ToolTurn(ctx, messages, readTools())
		if err != nil || ctx.Err() != nil {
			return nil, errInvestigationUnavailable
		}
		if len(reply.Calls) == 0 {
			if value, ok := parseProposal(reply.Content); ok && tools.valid(value) {
				return &value, nil
			}
			return nil, errInvestigationUnavailable
		}
		if len(reply.Calls) > maxCalls-callCount {
			for _, call := range reply.Calls {
				if err := tools.audit(ctx, call.Function.Name, false, "claim_tool_budget"); err != nil {
					if ctx.Err() != nil {
						return nil, errInvestigationUnavailable
					}
					return nil, err
				}
			}
			break
		}
		messages = append(messages, ChatMessage{Role: "assistant", ToolCalls: reply.Calls})
		for _, call := range reply.Calls {
			if call.ID == "" || call.Function.Name == "" {
				return nil, errInvestigationUnavailable
			}
			callCount++
			result, err := tools.call(ctx, call.Function.Name, call.Function.Arguments)
			if err != nil {
				if ctx.Err() != nil {
					return nil, errInvestigationUnavailable
				}
				return nil, fmt.Errorf("read claim evidence: %w", err)
			}
			messages = append(messages, ChatMessage{Role: "tool", ToolCallID: call.ID, Content: string(raw(result))})
		}
	}
	return nil, errInvestigationUnavailable
}
