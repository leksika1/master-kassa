package extrawork

import (
	"context"
	"crypto/sha256"
	"fmt"
	"maps"
	"strings"
	"time"

	"github.com/shopspring/decimal"
)

type Service struct {
	businessID int64
	store      Store
	guard      Guard
	parser     Parser
	catalog    Catalog
	llm        LLM
	clock      Clock
}

// New constructs the service shared by the bot and poller, as in register_extra_work.
func New(businessID int64, store Store, guard Guard, parser Parser, catalog Catalog, llm LLM, clock Clock) *Service {
	return &Service{businessID, store, guard, parser, catalog, llm, clock}
}

func (s *Service) now() time.Time {
	if s.clock == nil {
		return time.Now().UTC()
	}
	return s.clock.Now().UTC()
}

func open(order Order) error {
	if order.Status == closed || order.ClosedAt != nil {
		return FlowError("Заказ уже закрыт.")
	}
	return nil
}

func (s *Service) masterOpen(ctx context.Context, tx Tx, orderID, actor int64) (Order, error) {
	order, err := tx.MasterOrder(ctx, s.businessID, orderID, actor)
	if err != nil {
		return order, err
	}
	return order, open(order)
}

func (s *Service) clientOpen(ctx context.Context, tx Tx, orderID, actor int64) (Order, Client, error) {
	order, client, err := tx.ClientOrder(ctx, s.businessID, orderID, actor)
	if err != nil {
		return order, client, err
	}
	return order, client, open(order)
}

func (s *Service) lockedOrder(ctx context.Context, tx Tx, orderID int64) (Order, error) {
	order, err := tx.LockedOrder(ctx, orderID)
	if err != nil {
		return Order{}, err
	}
	if order == nil || order.BusinessID != s.businessID {
		return Order{}, FlowError("Заказ не найден.")
	}
	return *order, nil
}

func getDraft(ctx context.Context, tx Tx, orderID, draftID int64) (*Approval, error) {
	draft, err := tx.Approval(ctx, draftID)
	if err != nil {
		return nil, err
	}
	if draft == nil || draft.OrderID != orderID || draft.Type != DraftType {
		return nil, FlowError("Смета допработ не найдена.")
	}
	return draft, nil
}

func (s *Service) addApproval(ctx context.Context, tx Tx, orderID int64, action Action, kind string, amount decimal.Decimal, details Details, validUntil *time.Time) (Approval, error) {
	if action.Actor <= 0 || action.MessageID <= 0 || action.EventKey == "" || strings.TrimFunc(action.Text, pythonSpace) == "" {
		return Approval{}, fmt.Errorf("approval requires a recorded human action")
	}
	approval := Approval{OrderID: orderID, Type: kind, Purpose: PurposeExtra, Amount: &amount,
		Actor: action.Actor, MessageID: action.MessageID, EventKey: action.EventKey, RawText: action.Text,
		CreatedAt: s.now(), ValidUntil: validUntil, Details: details}
	id, err := tx.InsertApproval(ctx, approval)
	approval.ID = id
	return approval, err
}

func changeState(ctx context.Context, tx Tx, draft *Approval, state string, details Details) error {
	updated := maps.Clone(draft.Details)
	if updated == nil {
		updated = make(Details)
	}
	maps.Copy(updated, details)
	updated["state"] = state
	draft.Details = updated
	return tx.UpdateApprovalDetails(ctx, draft.ID, updated)
}

func audit(ctx context.Context, tx Tx, orderID int64, reason string, allowed bool) error {
	return tx.Audit(ctx, Audit{OrderID: orderID, Tool: NoticeKind, Reason: reason, Allowed: allowed})
}

func ensureInProgress(order Order) error {
	if order.Status != inProgress {
		return FlowError("Допработы можно предложить после начала ремонта.")
	}
	return nil
}

func (s *Service) Propose(ctx context.Context, orderID int64, action Action) (Proposal, error) {
	err := s.store.InTx(ctx, func(tx Tx) error {
		order, err := s.masterOpen(ctx, tx, orderID, action.Actor)
		if err != nil {
			return err
		}
		return ensureInProgress(order)
	})
	if err != nil {
		return Proposal{}, err
	}
	parsed, err := s.parser.Parse(ctx, action.Text)
	if err != nil {
		return Proposal{}, err
	}
	unmatched := append([]string(nil), parsed.Unmatched...)
	for _, item := range parsed.Items {
		if item.Confidence < 0.8 {
			unmatched = append(unmatched, item.SourcePhrase)
		}
	}
	if len(unmatched) > 0 || len(parsed.Items) == 0 {
		return Proposal{Unmatched: unmatched}, nil
	}
	lines, err := s.estimate(parsed.Items)
	if err != nil {
		return Proposal{}, err
	}
	result := Proposal{Lines: lines}
	err = s.store.InTx(ctx, func(tx Tx) error {
		order, err := s.masterOpen(ctx, tx, orderID, action.Actor)
		if err != nil {
			return err
		}
		if err := ensureInProgress(order); err != nil {
			return err
		}
		existing, err := tx.ApprovalForEvent(ctx, orderID, DraftType, action.EventKey)
		if err != nil {
			return err
		}
		if existing != nil {
			result.DraftID = existing.ID
			result.Lines, err = tx.ExtraLines(ctx, orderID, existing.ID)
			return err
		}
		if err := supersedeRootDrafts(ctx, tx, orderID); err != nil {
			return err
		}
		draft, err := s.saveDraft(ctx, tx, orderID, action, lines, action.Text, 0)
		result.DraftID = draft.ID
		return err
	})
	return result, err
}

func supersedeRootDrafts(ctx context.Context, tx Tx, orderID int64) error {
	drafts, err := tx.OpenRootDrafts(ctx, orderID)
	if err != nil {
		return err
	}
	for i := range drafts {
		draft := &drafts[i]
		if err := changeState(ctx, tx, draft, superseded, nil); err != nil {
			return err
		}
		rows, err := tx.ExtraLines(ctx, orderID, draft.ID)
		if err != nil {
			return err
		}
		if err := updateLines(ctx, tx, rows, declined); err != nil {
			return err
		}
		if err := audit(ctx, tx, orderID, "draft_superseded", true); err != nil {
			return err
		}
	}
	return nil
}

func (s *Service) saveDraft(ctx context.Context, tx Tx, orderID int64, action Action, rows []Line, finding string, parent int64) (Approval, error) {
	details := Details{"state": draftState, "finding": finding}
	if parent != 0 {
		details["parent"] = parent
	}
	draft, err := s.addApproval(ctx, tx, orderID, action, DraftType, total(rows), details, nil)
	if err != nil {
		return Approval{}, err
	}
	if err := tx.InsertExtraLines(ctx, orderID, draft.ID, rows); err != nil {
		return Approval{}, err
	}
	return draft, audit(ctx, tx, orderID, "draft_created", true)
}

func updateLines(ctx context.Context, tx Tx, lines []Line, state string) error {
	for i := range lines {
		lines[i].Status = state
	}
	return tx.UpdateExtraLines(ctx, lines)
}

type confirmation struct {
	order   Order
	client  Client
	draft   *Approval
	lines   []Line
	method  *SavedMethod
	balance LimitBalance
}

func (c confirmation) usesLimit() bool {
	return c.draft.Details.id("parent") == 0 && c.method != nil && c.balance.Covers(c.draft.amount())
}

func (s *Service) confirmation(ctx context.Context, tx Tx, orderID, draftID, actor int64) (confirmation, error) {
	var c confirmation
	var err error
	c.order, err = s.masterOpen(ctx, tx, orderID, actor)
	if err != nil {
		return c, err
	}
	c.draft, err = getDraft(ctx, tx, orderID, draftID)
	if err != nil {
		return c, err
	}
	state := c.draft.Details.text("state")
	if state == superseded {
		return c, FlowError("Эта смета заменена. Подтвердите последнюю версию.")
	}
	if state != draftState {
		return c, nil
	}
	c.client, err = tx.Client(ctx, c.order.ClientID)
	if err != nil {
		return c, err
	}
	if c.client.TGID == 0 {
		return c, FlowError("Попросите клиента открыть заказ через Telegram.")
	}
	c.lines, err = tx.ExtraLines(ctx, orderID, draftID)
	if err != nil {
		return c, err
	}
	if err = s.checkDraftQuantities(c.lines); err != nil {
		return c, err
	}
	c.balance, err = s.balance(ctx, tx, c.order, c.client)
	if err != nil {
		return c, err
	}
	c.method, err = tx.SavedMethod(ctx, c.client.ID)
	return c, err
}

func (s *Service) Confirm(ctx context.Context, orderID, draftID int64, action Action) (string, error) {
	var snapshot confirmation
	err := s.store.InTx(ctx, func(tx Tx) error {
		var err error
		snapshot, err = s.confirmation(ctx, tx, orderID, draftID, action.Actor)
		return err
	})
	if err != nil {
		return "", err
	}
	state := snapshot.draft.Details.text("state")
	if state != draftState {
		return state, nil
	}
	var generated string
	if !snapshot.usesLimit() {
		generated = explanation(ctx, s.llm, snapshot.draft.Details.text("finding"), snapshot.lines, snapshot.draft.amount(), snapshot.balance.Available)
	}
	if err := ctx.Err(); err != nil {
		return "", err
	}
	err = s.store.InTx(ctx, func(tx Tx) error {
		current, err := s.confirmation(ctx, tx, orderID, draftID, action.Actor)
		if err != nil {
			return err
		}
		state = current.draft.Details.text("state")
		if state != draftState {
			return nil
		}
		master, err := s.addApproval(ctx, tx, orderID, action, masterEstimate, current.draft.amount(), Details{"draft_id": draftID}, nil)
		if err != nil {
			return err
		}
		if err := changeState(ctx, tx, current.draft, awaiting, Details{"master_id": master.ID}); err != nil {
			return err
		}
		for i := range current.lines {
			current.lines[i].ApprovalID = master.ID
		}
		if err := tx.UpdateExtraLines(ctx, current.lines); err != nil {
			return err
		}
		state = awaiting
		if current.usesLimit() {
			state = approved
			return s.reserveLimit(ctx, tx, current, master.ID)
		}
		return offer(ctx, tx, current.order, current.client, current.draft, current.lines, current.method, generated)
	})
	return state, err
}

func (s *Service) reserveLimit(ctx context.Context, tx Tx, c confirmation, masterID int64) error {
	grant := c.balance.Grant
	amount := c.draft.amount()
	details := Details{"limit_consent_id": grant.ID, "master_approval_id": masterID,
		"payment_method_id": c.method.ID, "classification": "limit"}
	consent, err := s.addApproval(ctx, tx, c.order.ID, grant.sourceAction(fmt.Sprintf("%s%d", ReservationPrefix, c.draft.ID)),
		clientLimit, amount, details, grant.ValidUntil)
	if err != nil {
		return err
	}
	if err := accept(ctx, tx, c.draft, c.lines, consent.ID, cardMode); err != nil {
		return err
	}
	remaining := "без ограничения суммы"
	if c.balance.Available != nil {
		remaining = "остаток " + money(c.balance.Available.Sub(amount))
	}
	text := fmt.Sprintf("Нашли: %s. Делаем за %s в рамках вашего лимита (%s).\n%s",
		truncate(c.draft.Details.text("finding"), 700), money(amount), remaining, itemsText(c.lines))
	if err := tell(ctx, tx, c.order.ID, c.client.TGID, fmt.Sprintf("limit:%d", c.draft.ID), text, nil, ""); err != nil {
		return err
	}
	if err := ready(ctx, tx, c.order, c.draft); err != nil {
		return err
	}
	return audit(ctx, tx, c.order.ID, "covered_by_limit", true)
}

func accept(ctx context.Context, tx Tx, draft *Approval, rows []Line, consentID int64, mode string) error {
	for i := range rows {
		if rows[i].Status == proposed {
			rows[i].Status = approved
		}
	}
	if err := tx.UpdateExtraLines(ctx, rows); err != nil {
		return err
	}
	accepted, exists := draft.Details["accepted_consent_id"]
	if !exists {
		accepted = consentID
	}
	return changeState(ctx, tx, draft, approved, Details{"consent_id": consentID, "mode": mode, "accepted_consent_id": accepted})
}

func cardKey(method SavedMethod) string {
	digest := sha256.Sum256([]byte(method.ID))
	return fmt.Sprintf("%x", digest[:8])
}
