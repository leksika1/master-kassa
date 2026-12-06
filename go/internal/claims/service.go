package claims

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	"github.com/leksika1/master-kassa/go/internal/llm"
)

// Service handles client claims and has no direct provider write access.
type Service struct {
	businessID int64
	catalog    Catalog
	store      Store
	guard      Guard
	mcp        MCPReader
	llm        LLM
	clock      Clock
}

type systemClock struct{}

func (systemClock) Now() time.Time { return time.Now().UTC().Truncate(time.Microsecond) }

// New creates the claims service for a single business; a nil LLM enables manual review.
func New(businessID int64, catalog Catalog, store Store, guard Guard, mcp MCPReader, llm LLM, clock Clock) *Service {
	if clock == nil {
		clock = systemClock{}
	}
	if catalog.Warranty == nil {
		catalog.Warranty = map[string]WarrantyRule{}
	}
	return &Service{businessID: businessID, catalog: catalog, store: store, guard: guard, mcp: mcp, llm: llm, clock: clock}
}

var orderReference = regexp.MustCompile(`(?i)(заказ(?:а|у|ом|е)?[\s\p{Z}\x{85}]+|[#№][\s\p{Z}\x{85}]*)(?:[#№])?[\s\p{Z}\x{85}]*(\p{Nd}{1,10})`)

func word(r rune) bool { return r == '_' || unicode.IsLetter(r) || unicode.IsNumber(r) }

func referencedOrders(complaint string) map[int64]bool {
	refs := make(map[int64]bool)
	// Go's regexp word boundary is ASCII; Python's also recognizes Cyrillic.
	for offset := 0; offset < len(complaint); {
		match := orderReference.FindStringSubmatchIndex(complaint[offset:])
		if match == nil {
			break
		}
		start, end := offset+match[0], offset+match[1]
		first, size := utf8.DecodeRuneInString(complaint[start:])
		before, _ := utf8.DecodeLastRuneInString(complaint[:start])
		after, _ := utf8.DecodeRuneInString(complaint[end:])
		if ((first != '#' && first != '№') && word(before)) || word(after) {
			offset = start + size
			continue
		}
		id, err := strconv.ParseInt(asciiDigits(complaint[offset+match[4]:offset+match[5]]), 10, 64)
		if err == nil {
			refs[id] = true
		}
		offset = end
	}
	return refs
}

// Choices mirrors Claims.choices, including explicit references to other orders.
func (s *Service) Choices(ctx context.Context, actor int64, complaint string) ([]OrderChoice, error) {
	rows, err := s.store.ClientOrders(ctx, s.businessID, actor)
	if err != nil {
		return nil, err
	}
	refs := referencedOrders(complaint)
	if len(refs) > 0 {
		matches := make([]OrderChoice, 0, len(rows))
		for _, row := range rows {
			if refs[row.ID] {
				matches = append(matches, row)
			}
		}
		if len(matches) == 0 {
			return nil, FlowError("Заказ с таким номером не найден среди ваших заказов.")
		}
		rows = matches
	}
	slices.SortFunc(rows, func(a, b OrderChoice) int { return compareIDs(b.ID, a.ID) })
	return rows, nil
}

func (s *Service) clientOrder(tx Tx, id, actor int64) (*Order, error) {
	order, err := tx.Order(id, true)
	if err != nil {
		return nil, err
	}
	if order == nil || order.BusinessID != s.businessID || actor == 0 || order.ClientTelegramID != actor {
		return nil, FlowError("Заказ не найден.")
	}
	return order, nil
}

func (s *Service) byMessage(tx Tx, action HumanAction, orderID int64) (*Approval, error) {
	claim, err := tx.ClaimByMessage(s.businessID, action.Actor, action.EventKey)
	if err == nil && claim != nil && claim.OrderID != orderID {
		return nil, FlowError(fmt.Sprintf("Эта претензия уже оформлена по заказу №%d.", claim.OrderID))
	}
	return claim, err
}

// Submit saves the claim before making tool calls. The business lock makes
// deduplication by Telegram message atomic across all orders in the business.
func (s *Service) Submit(ctx context.Context, orderID int64, action HumanAction) (int64, error) {
	action.Text = strings.TrimSpace(action.Text)
	if n := utf8.RuneCountInString(action.Text); n < 1 || n > 4000 {
		return 0, FlowError("Опишите проблему сообщением до 4000 символов.")
	}
	var claim Approval
	var alreadySaved bool
	var modelText string
	initial := manualReview()
	err := s.store.Transaction(ctx, func(tx Tx) error {
		business, err := mustRow(tx.Business(s.businessID, true))
		if err != nil {
			return err
		}
		order, err := s.clientOrder(tx, orderID, action.Actor)
		if err != nil {
			return err
		}
		existing, err := s.byMessage(tx, action, orderID)
		if err != nil {
			return err
		}
		if existing != nil {
			claim, alreadySaved = *existing, true
			return nil
		}
		if len(business.OwnerIDs) == 0 {
			return FlowError("Приём претензий пока недоступен. Обратитесь в сервис.")
		}
		if err = llm.Admit(ctx); err != nil {
			return err
		}
		modelText = llm.MaskKnown(action.Text, order.ClientName, order.ClientEmail, order.ClientPhone)
		claim, err = recordedApproval(order.ID, action, claimType, nil, s.clock.Now(), initial)
		if err != nil {
			return err
		}
		claim.ID, err = tx.InsertApproval(claim)
		return err
	})
	if err != nil || alreadySaved {
		return claim.ID, err
	}

	tools := s.newTools(orderID, claim.CreatedAt)
	value, err := s.investigate(ctx, modelText, tools)
	if ctx.Err() != nil {
		return claim.ID, ctx.Err()
	}
	if err != nil && !errors.Is(err, errInvestigationUnavailable) {
		return claim.ID, err
	}
	details, err := s.proposalDetails(ctx, orderID, value, tools)
	if err != nil {
		return claim.ID, err
	}
	return claim.ID, s.finishInvestigation(ctx, orderID, claim.ID, details)
}

func (s *Service) ExistingSubmission(ctx context.Context, actor int64, event string) (*Approval, error) {
	var saved *Approval
	err := s.store.Transaction(ctx, func(tx Tx) error {
		var err error
		saved, err = tx.ClaimByMessage(s.businessID, actor, event)
		return err
	})
	return saved, err
}

func (s *Service) RecoverInvestigations(ctx context.Context) error {
	pending, err := s.store.PendingInvestigations(ctx, s.businessID, s.clock.Now().Add(-investigationDeadline))
	if err != nil {
		return err
	}
	for _, claim := range pending {
		if err := s.finishInvestigation(ctx, claim.OrderID, claim.ID, manualReview()); err != nil {
			return err
		}
	}
	return nil
}

func (s *Service) finishInvestigation(ctx context.Context, orderID, claimID int64, details Fields) error {
	return s.store.Transaction(ctx, func(tx Tx) error {
		order, err := mustRow(tx.Order(orderID, true))
		if err != nil {
			return err
		}
		if order.BusinessID != s.businessID {
			return nil
		}
		saved, err := tx.Approval(claimID)
		if err != nil {
			return err
		}
		if saved == nil || saved.Type != claimType || saved.OrderID != orderID ||
			!maps.EqualFunc(manualReview(), saved.Details, func(a, b json.RawMessage) bool { return bytes.Equal(a, b) }) {
			return nil
		}
		hasCard, err := tx.HasProposalCard(orderID, claimID)
		if err != nil || hasCard {
			return err
		}
		business, err := mustRow(tx.Business(order.BusinessID, false))
		if err != nil || len(business.OwnerIDs) == 0 {
			return err
		}
		saved.Details = details
		if err = tx.SaveApproval(*saved); err != nil {
			return err
		}
		ok := field[string](details, "state") == proposed
		reason := "manual_review"
		if ok {
			reason = field[string](details, "decision")
		}
		if err = audit(tx, order.ID, "claim_investigation", ok, reason); err != nil {
			return err
		}
		return ownerCards(tx, *order, *business, *saved)
	})
}

func manualReview() Fields {
	return fields(map[string]any{
		"state": review, "version": 1, "decision": review,
		"owner_text": "Данных для предложения недостаточно. Проверьте обращение вручную.",
	})
}

func (s *Service) proposalDetails(ctx context.Context, orderID int64, value *proposal, tools *claimTools) (Fields, error) {
	details := manualReview()
	if value == nil {
		return details, nil
	}
	details = withFields(details, map[string]any{
		"state": proposed, "decision": value.Decision, "payment_ref": value.PaymentRef,
		"line_indexes": value.LineIndexes, "warranty_category": value.WarrantyCategory,
		"owner_text": fmt.Sprintf("Изучены данные заказа №%d и правила гарантии.", orderID),
		"warranty":   s.rule(value.WarrantyCategory),
	})
	if !isRefund(value.Decision) {
		return details, nil
	}
	evidence := tools.payments[*value.PaymentRef]
	indexes := slices.Clone(value.LineIndexes)
	if value.Decision == refundFull {
		for index := range evidence.categories {
			indexes = append(indexes, index)
		}
	}
	slices.Sort(indexes)
	details = withFields(details, map[string]any{
		"line_indexes": indexes, "line_categories": categoryMap(evidence.categories),
		"line_warranties": evidence.warranties, "warranty_rules": s.rules(evidence.categories),
	})
	err := s.store.Transaction(ctx, func(tx Tx) error {
		order, err := mustRow(tx.Order(orderID, false))
		if err != nil {
			return err
		}
		amount, lines, err := s.preview(ctx, tx, *order, &evidence.payment, indexes)
		var violation *GuardViolation
		if errors.As(err, &violation) {
			details = withFields(details, map[string]any{"state": review, "owner_text": violation.Error()})
			return nil
		}
		if err == nil {
			details = withFields(details, s.refundDetails(amount, lines))
		}
		return err
	})
	return details, err
}

func (s *Service) rule(category *string) *namedWarranty {
	if category != nil {
		if rule, exists := s.catalog.Warranty[*category]; exists {
			return &namedWarranty{Category: *category, WarrantyRule: rule}
		}
	}
	return nil
}

func (s *Service) rules(categories []*string) map[string]namedWarranty {
	rules := make(map[string]namedWarranty)
	for _, category := range categories {
		if rule := s.rule(category); rule != nil {
			rules[*category] = *rule
		}
	}
	return rules
}

func categoryMap(categories []*string) map[string]*string {
	result := make(map[string]*string, len(categories))
	for index, category := range categories {
		result[strconv.Itoa(index)] = category
	}
	return result
}

var paymentPurposes = map[string]string{"diagnostics": "диагностика", "final": "итоговый ремонт", "extra": "допработы"}

func paymentLabel(payment Payment) string {
	date, verb := payment.CreatedAt, "создан"
	if payment.ProviderPaidAt != nil {
		date, verb = *payment.ProviderPaidAt, "оплачен"
	}
	return fmt.Sprintf("№%d · %s · %s %s", payment.ID, paymentPurposes[payment.Purpose], verb, date.UTC().Format(time.DateOnly))
}

func ownerCards(tx Tx, order Order, business Business, claim Approval) error {
	var label *string
	if ref := field[int64](claim.Details, "payment_ref"); ref != 0 {
		payment, err := tx.Payment(ref)
		if err != nil {
			return err
		}
		if payment != nil {
			text := paymentLabel(*payment)
			label = &text
		}
	}
	data := withFields(claim.Details, map[string]any{
		"claim_id": claim.ID, "complaint": truncate(claim.Text, 700), "payment_label": label,
	})
	for _, owner := range business.OwnerIDs {
		suffix := fmt.Sprintf("%d:%d:%d", claim.ID, field[int](claim.Details, "version"), owner)
		if err := notify(tx, order.ID, owner, "claim_proposal", suffix, data); err != nil {
			return err
		}
	}
	return nil
}

type ownerClaim struct {
	claim    *Approval
	order    *Order
	business *Business
}

func (s *Service) getOwnerClaim(tx Tx, claimID, actor int64, version int) (ownerClaim, error) {
	claim, err := tx.Approval(claimID)
	if err != nil {
		return ownerClaim{}, err
	}
	if claim == nil || claim.Type != claimType {
		return ownerClaim{}, FlowError("Претензия не найдена.")
	}
	order, err := tx.Order(claim.OrderID, true)
	if err != nil {
		return ownerClaim{}, err
	}
	if order == nil || order.BusinessID != s.businessID {
		return ownerClaim{}, FlowError("Претензия не найдена.")
	}
	business, err := mustRow(tx.Business(order.BusinessID, false))
	if err != nil {
		return ownerClaim{}, err
	}
	if !slices.Contains(business.OwnerIDs, actor) {
		return ownerClaim{}, FlowError("Решение по претензии доступно владельцу.")
	}
	claim, err = mustRow(tx.Approval(claimID))
	if err != nil {
		return ownerClaim{}, err
	}
	if field[int](claim.Details, "version") != version {
		return ownerClaim{}, FlowError("Предложение уже изменилось. Откройте свежую карточку.")
	}
	return ownerClaim{claim, order, business}, nil
}

func (s *Service) withOwnerClaim(ctx context.Context, claimID, actor int64, version int, openOnly bool, work func(Tx, ownerClaim) error) error {
	return s.store.Transaction(ctx, func(tx Tx) error {
		record, err := s.getOwnerClaim(tx, claimID, actor, version)
		if err != nil {
			return err
		}
		state := field[string](record.claim.Details, "state")
		if openOnly && state != proposed && state != review {
			return FlowError("По претензии уже принято решение.")
		}
		return work(tx, record)
	})
}

func (r ownerClaim) payment(tx Tx) (*Payment, error) {
	ref := field[*int64](r.claim.Details, "payment_ref")
	if ref == nil {
		return nil, FlowError("У предложения нет платёжных позиций для изменения.")
	}
	payment, err := tx.Payment(*ref)
	if err == nil && (payment == nil || payment.OrderID != r.order.ID) {
		return nil, FlowError("У предложения нет платёжных позиций для изменения.")
	}
	return payment, err
}

type PaymentChoice struct {
	ID    int64
	Label string
}

func (s *Service) PaymentChoices(ctx context.Context, claimID, actor int64, version int) ([]PaymentChoice, error) {
	var choices []PaymentChoice
	err := s.withOwnerClaim(ctx, claimID, actor, version, true, func(tx Tx, r ownerClaim) error {
		payments, err := tx.Payments(r.order.ID)
		if err != nil {
			return err
		}
		for _, row := range payments {
			if row.Status == succeeded && row.PaymentID != "" {
				choices = append(choices, PaymentChoice{row.ID, paymentLabel(row)})
			}
		}
		slices.SortFunc(choices, func(a, b PaymentChoice) int { return compareIDs(b.ID, a.ID) })
		return nil
	})
	return choices, err
}

func (s *Service) SelectPayment(ctx context.Context, claimID int64, version int, action HumanAction, paymentRef int64) error {
	return s.withOwnerClaim(ctx, claimID, action.Actor, version, true, func(tx Tx, r ownerClaim) error {
		payment, err := tx.Payment(paymentRef)
		if err != nil {
			return err
		}
		if payment == nil || payment.OrderID != r.order.ID || payment.Status != succeeded || payment.PaymentID == "" {
			return FlowError("Выберите успешный платёж по этой претензии.")
		}
		tools := s.newTools(r.order.ID, r.claim.CreatedAt)
		if _, err := tools.loadOrder(tx, r.order); err != nil {
			return err
		}
		evidence := tools.payments[payment.ID]
		r.claim.Details = fields(map[string]any{
			"state": review, "version": version + 1, "decision": review, "payment_ref": payment.ID,
			"owner_text": "Платёж выбран владельцем. Выберите позиции для возврата.", "line_indexes": []int{},
			"line_categories": categoryMap(evidence.categories), "line_warranties": evidence.warranties,
			"warranty_category": nil, "warranty_rules": s.rules(evidence.categories),
			"selected_by": action.Actor, "selection_message_id": action.MessageID,
		})
		if err := tx.SaveApproval(*r.claim); err != nil {
			return err
		}
		if err := audit(tx, r.order.ID, "claim_change", true, "owner_selected_payment"); err != nil {
			return err
		}
		return ownerCards(tx, *r.order, *r.business, *r.claim)
	})
}

func (s *Service) Editable(ctx context.Context, claimID, actor int64, version int) ([]json.RawMessage, []int, error) {
	var items []json.RawMessage
	var selected []int
	err := s.withOwnerClaim(ctx, claimID, actor, version, true, func(tx Tx, r ownerClaim) error {
		payment, err := r.payment(tx)
		if err != nil {
			return err
		}
		items, err = receiptItems(payment.Receipt)
		selected = field[[]int](r.claim.Details, "line_indexes")
		return err
	})
	return items, selected, err
}

func (s *Service) Change(ctx context.Context, claimID int64, version int, action HumanAction, indexes []int) error {
	indexes = slices.Clone(indexes)
	slices.Sort(indexes)
	var denial *GuardViolation
	err := s.withOwnerClaim(ctx, claimID, action.Actor, version, true, func(tx Tx, r ownerClaim) error {
		payment, err := r.payment(tx)
		if err != nil {
			return err
		}
		amount, lines, err := s.preview(ctx, tx, *r.order, payment, indexes)
		if errors.As(err, &denial) {
			return nil // Preserve the denial audit and any external-refund review notice.
		}
		if err != nil {
			return err
		}
		items, err := receiptItems(payment.Receipt)
		if err != nil {
			return err
		}
		categories := field[map[string]*string](r.claim.Details, "line_categories")
		category := selectedCategory(field[*string](r.claim.Details, "warranty_category"), categories, indexes)
		decision := refundPartial
		if len(indexes) == len(items) {
			decision = refundFull
		}
		r.claim.Details = withFields(withFields(r.claim.Details, s.refundDetails(amount, lines)), map[string]any{
			"version": version + 1, "state": proposed, "decision": decision, "line_indexes": indexes,
			"owner_text": "Состав возврата изменён владельцем.", "warranty_category": category, "warranty": s.rule(category),
			"edited_by": action.Actor, "edit_message_id": action.MessageID,
		})
		if err := tx.SaveApproval(*r.claim); err != nil {
			return err
		}
		if err := audit(tx, r.order.ID, "claim_change", true, decision); err != nil {
			return err
		}
		return ownerCards(tx, *r.order, *r.business, *r.claim)
	})
	if err == nil && denial != nil {
		return denial
	}
	return err
}

func selectedCategory(current *string, categories map[string]*string, indexes []int) *string {
	var first *string
	for _, index := range indexes {
		category := categories[strconv.Itoa(index)]
		if (category == nil && current == nil) || (category != nil && current != nil && *category == *current) {
			return current
		}
		if first == nil && category != nil && *category != "" {
			first = category
		}
	}
	return first
}

func needsWarrantyDecision(data Fields) bool {
	if !isRefund(field[string](data, "decision")) {
		return false
	}
	indexes := field[[]int](data, "line_indexes")
	coverage := field[map[string]lineWarranty](data, "line_warranties")
	for _, index := range indexes {
		if within := coverage[strconv.Itoa(index)].Within; within == nil || !*within {
			return true
		}
	}
	return len(indexes) == 0
}

func (s *Service) Approve(ctx context.Context, claimID int64, version int, action HumanAction, acceptException bool, paymentRef *int64) (Fields, error) {
	var payment *Payment
	var consent *Approval
	err := s.withOwnerClaim(ctx, claimID, action.Actor, version, false, func(tx Tx, r ownerClaim) error {
		details := r.claim.Details
		state, decision := field[string](details, "state"), field[string](details, "decision")
		if state != proposed && state != approved {
			return FlowError("Это предложение недоступно для подтверждения.")
		}
		if !isRefund(decision) {
			if state == proposed {
				return closeClaim(tx, r, action, true)
			}
			return nil
		}
		var err error
		payment, err = r.payment(tx)
		if err != nil {
			return err
		}
		if paymentRef != nil && *paymentRef != payment.ID {
			return FlowError("Платёж не совпадает с карточкой. Откройте свежее предложение.")
		}
		consent, err = s.refundConsent(tx, r, version, action, *payment, acceptException)
		return err
	})
	if err != nil || consent == nil {
		return nil, err
	}
	result, err := s.issue(ctx, consent.OrderID, *consent, *payment)
	var violation *GuardViolation
	if errors.As(err, &violation) {
		if reopenErr := s.reopenIfUnreserved(ctx, claimID, version, *consent, violation); reopenErr != nil {
			return nil, reopenErr
		}
	}
	return result, err
}

func (s *Service) refundConsent(tx Tx, r ownerClaim, version int, action HumanAction, payment Payment, acceptException bool) (*Approval, error) {
	claim := r.claim
	eventKey := fmt.Sprintf("claim:%d:%d", claim.ID, version)
	indexes := field[[]int](claim.Details, "line_indexes")
	consent, err := tx.ApprovalForEvent(r.order.ID, ownerRefundType, eventKey)
	if err != nil {
		return nil, err
	}
	if consent == nil && field[string](claim.Details, "state") == approved {
		legacy, err := tx.ApprovalForEvent(r.order.ID, ownerRefundType, fmt.Sprintf("claim:%d", claim.ID))
		if err != nil {
			return nil, err
		}
		if legacy != nil && field[int](legacy.Details, "version") == version {
			consent = legacy
		}
	}
	if consent != nil {
		previous, ok := strictIndexes(consent.Details["line_indexes"])
		if field[int64](consent.Details, "payment_op_id") != payment.ID ||
			!ok || !slices.Equal(previous, indexes) {
			return nil, FlowError("Платёж или позиции не совпадают с подтверждённым возвратом.")
		}
		return consent, nil
	}
	if needsWarrantyDecision(claim.Details) && !acceptException {
		return nil, FlowError("Явно подтвердите возврат по позициям с истёкшим или неизвестным сроком гарантии.")
	}
	amount, err := parseDecimal(field[string](claim.Details, "amount"))
	if err != nil {
		return nil, err
	}
	action.EventKey = eventKey
	newConsent, err := recordedApproval(r.order.ID, action, ownerRefundType, &amount, s.clock.Now(), fields(map[string]any{
		"claim_id": claim.ID, "version": version, "payment_op_id": payment.ID, "line_indexes": indexes,
		"warranty_exception": acceptException, "reason": strings.Join(strings.Fields(claim.Text), " "),
		"description": fmt.Sprintf("Возврат по претензии №%d, заказ №%d", claim.ID, r.order.ID),
	}))
	if err != nil {
		return nil, err
	}
	newConsent.ID, err = tx.InsertApproval(newConsent)
	if err != nil {
		return nil, err
	}
	claim.Details = withFields(claim.Details, map[string]any{"state": approved})
	if err := tx.SaveApproval(*claim); err != nil {
		return nil, err
	}
	return &newConsent, audit(tx, r.order.ID, "claim_approve", true, field[string](claim.Details, "decision"))
}

func (s *Service) reopenIfUnreserved(ctx context.Context, claimID int64, version int, consent Approval, denial *GuardViolation) error {
	return s.store.Transaction(ctx, func(tx Tx) error {
		order, err := mustRow(tx.Order(consent.OrderID, true))
		if err != nil {
			return err
		}
		claim, err := mustRow(tx.Approval(claimID))
		if err != nil || field[int](claim.Details, "version") != version {
			return err
		}
		reserved, err := tx.RefundExistsForApproval(consent.ID)
		if err != nil || reserved {
			return err
		}
		current, err := mustRow(tx.Approval(consent.ID))
		if err != nil {
			return err
		}
		at := s.clock.Now().UTC()
		current.ValidUntil = &at
		if err := tx.SaveApproval(*current); err != nil {
			return err
		}
		claim.Details = withFields(claim.Details, map[string]any{
			"state": review, "version": version + 1, "owner_text": denial.Error(),
		})
		if err := tx.SaveApproval(*claim); err != nil {
			return err
		}
		business, err := mustRow(tx.Business(order.BusinessID, false))
		if err != nil {
			return err
		}
		if err := audit(tx, order.ID, "claim_reopen", true, denial.Reason); err != nil {
			return err
		}
		return ownerCards(tx, *order, *business, *claim)
	})
}

func (s *Service) Reject(ctx context.Context, claimID int64, version int, action HumanAction) error {
	return s.withOwnerClaim(ctx, claimID, action.Actor, version, true, func(tx Tx, r ownerClaim) error {
		return closeClaim(tx, r, action, false)
	})
}

func claimResolutionText(order int64, decision string) string {
	message := map[string]string{
		redo:                "согласован повторный осмотр. Запросите время у мастера.",
		reject:              "владелец отклонил претензию. За подробностями обратитесь в сервис.",
		"proposal_rejected": "владелец отклонил предложенное решение. Уточните дальнейшие действия в сервисе.",
	}[decision]
	if message == "" {
		message = "владелец рассмотрел претензию. За подробностями обратитесь в сервис."
	}
	return fmt.Sprintf("По заказу №%d %s", order, message)
}
func closeClaim(tx Tx, r ownerClaim, action HumanAction, accept bool) error {
	state, tool, reason := rejected, "claim_reject", "owner_rejected_proposal"
	decision := "proposal_rejected"
	if accept {
		decision = field[string](r.claim.Details, "decision")
		state, tool, reason = approved, "claim_approve", decision
	}
	message := claimResolutionText(r.order.ID, decision)
	r.claim.Details = withFields(r.claim.Details, map[string]any{
		"state": state, "decided_by": action.Actor, "decision_message_id": action.MessageID,
	})
	if err := tx.SaveApproval(*r.claim); err != nil {
		return err
	}
	if err := audit(tx, r.order.ID, tool, true, reason); err != nil {
		return err
	}
	key := strconv.FormatInt(r.claim.ID, 10)
	if err := notify(tx, r.order.ID, r.claim.Actor, "claim_resolution", key, fields(map[string]any{
		"claim_id": r.claim.ID, "decision": decision, "message": message,
	})); err != nil || decision != redo {
		return err
	}
	return notify(tx, r.order.ID, r.order.MasterTelegramID, "claim_redo_master", key, fields(map[string]any{"claim_id": r.claim.ID}))
}

func redoClaim(tx Tx, claimID int64) (*Approval, error) {
	claim, err := tx.Approval(claimID)
	if err != nil {
		return nil, err
	}
	if claim == nil || claim.Type != claimType || field[string](claim.Details, "state") != approved || field[string](claim.Details, "decision") != redo {
		return nil, FlowError("Запись на повторный осмотр недоступна.")
	}
	return claim, nil
}

func (s *Service) RequestVisit(ctx context.Context, claimID, actor int64) error {
	return s.store.Transaction(ctx, func(tx Tx) error {
		claim, err := redoClaim(tx, claimID)
		if err != nil {
			return err
		}
		order, err := s.clientOrder(tx, claim.OrderID, actor)
		if err != nil {
			return err
		}
		if claim.Actor != actor {
			return FlowError("Претензия не найдена.")
		}
		return notify(tx, order.ID, order.MasterTelegramID, "claim_visit_request", strconv.FormatInt(claimID, 10), fields(map[string]any{"claim_id": claimID}))
	})
}

func (s *Service) SuggestVisit(ctx context.Context, claimID, actor int64, action *HumanAction) error {
	return s.store.Transaction(ctx, func(tx Tx) error {
		claim, err := redoClaim(tx, claimID)
		if err != nil {
			return err
		}
		order, err := tx.Order(claim.OrderID, true)
		if err != nil {
			return err
		}
		if order == nil || order.BusinessID != s.businessID || order.MasterTelegramID != actor {
			return FlowError("Заказ не найден.")
		}
		business, err := mustRow(tx.Business(s.businessID, false))
		if err != nil {
			return err
		}
		if !slices.Contains(business.MasterIDs, actor) {
			return FlowError("Действие доступно мастеру.")
		}
		if action == nil {
			return nil
		}
		text := strings.TrimSpace(action.Text)
		if text == "" || utf8.RuneCountInString(text) > 240 {
			return FlowError("Укажите дату и время сообщением до 240 символов.")
		}
		key := fmt.Sprintf("%d:%s", claimID, action.EventKey)
		return notify(tx, order.ID, claim.Actor, "claim_visit_time", key, fields(map[string]any{"claim_id": claimID, "time": text}))
	})
}
