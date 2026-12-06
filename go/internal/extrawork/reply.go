package extrawork

import (
	"context"
	"encoding/json"
	"fmt"
	"maps"
	"strconv"
	"strings"
	"time"

	"github.com/shopspring/decimal"
)

func checkOffer(draft *Approval, version int64) error {
	if draft.Details.text("state") != awaiting || draft.Details.id("offer_version") != version {
		return FlowError("Этот запрос уже обработан. Откройте актуальную смету.")
	}
	return nil
}

func (s *Service) CheckReply(ctx context.Context, target OfferRef, actor int64) error {
	return s.store.InTx(ctx, func(tx Tx) error {
		if _, _, err := s.clientOpen(ctx, tx, target.OrderID, actor); err != nil {
			return err
		}
		draft, err := getDraft(ctx, tx, target.OrderID, target.DraftID)
		if err != nil {
			return err
		}
		return checkOffer(draft, target.Version)
	})
}

func (s *Service) FindReply(ctx context.Context, actor, replyTo int64) (*OfferRef, error) {
	if replyTo == 0 {
		return nil, nil
	}
	var target *OfferRef
	err := s.store.InTx(ctx, func(tx Tx) error {
		notice, err := tx.DeliveredOffer(ctx, s.businessID, actor, replyTo)
		if err != nil || notice == nil {
			return err
		}
		ref, err := parseOffer(notice.OrderID, notice.Data.text("offer"))
		if err != nil {
			return err
		}
		draft, err := getDraft(ctx, tx, ref.OrderID, ref.DraftID)
		if err != nil {
			return err
		}
		target = &ref
		return checkOffer(draft, ref.Version)
	})
	return target, err
}

// FindUncertainReply uses only a button from a reply authored by this bot.
// The notification must still be in the uncertain state for this recipient.
func (s *Service) FindUncertainReply(ctx context.Context, actor int64, button string) (*OfferRef, error) {
	parts := strings.Split(button, ":")
	if len(parts) != 4 || parts[0] != "mk" || parts[1] != "x_reply" {
		return nil, nil
	}
	orderID, err := strconv.ParseInt(parts[2], 10, 64)
	if err != nil || orderID <= 0 {
		return nil, nil
	}
	ref, err := parseOffer(orderID, parts[3])
	if err != nil {
		return nil, nil
	}
	var target *OfferRef
	err = s.store.InTx(ctx, func(tx Tx) error {
		notice, err := tx.UncertainOffer(ctx, s.businessID, actor, orderID, parts[3])
		if err != nil || notice == nil {
			return err
		}
		draft, err := getDraft(ctx, tx, orderID, ref.DraftID)
		if err != nil {
			return err
		}
		target = &ref
		return checkOffer(draft, ref.Version)
	})
	return target, err
}

// Reply processes a button callback or a classified reply to a specific offer.
// The bot resolves replyTo against a delivered offer or its ForceReply prompt.
func (s *Service) Reply(ctx context.Context, target OfferRef, action Action, choice string, replyTo int64) (string, error) {
	if choice != "" && choice != yes && choice != no {
		return "", FlowError("Неизвестный ответ.")
	}
	result := classification{Label: choice}
	if choice == "" {
		if replyTo == 0 {
			return "", FlowError("Ответьте на сообщение с актуальной сметой.")
		}
		var lines []Line
		var alreadyUsed bool
		err := s.store.InTx(ctx, func(tx Tx) error {
			if _, _, err := s.clientOpen(ctx, tx, target.OrderID, action.Actor); err != nil {
				return err
			}
			draft, err := getDraft(ctx, tx, target.OrderID, target.DraftID)
			if err != nil {
				return err
			}
			alreadyUsed, err = tx.HasClientReply(ctx, action.Actor, action.EventKey)
			if err != nil || alreadyUsed {
				return err
			}
			if err := checkOffer(draft, target.Version); err != nil {
				return err
			}
			lines, err = tx.ExtraLines(ctx, target.OrderID, draft.ID)
			return err
		})
		if err != nil {
			return "", err
		}
		if alreadyUsed {
			return repeated, nil
		}
		result = classify(ctx, s.llm, action.Text, lines)
		if err := ctx.Err(); err != nil {
			return "", err
		}
	} else {
		replyTo = action.MessageID
	}
	var issue bool
	label := result.Label
	err := s.store.InTx(ctx, func(tx Tx) error {
		if err := tx.LockClientChat(ctx, action.Actor); err != nil {
			return err
		}
		order, client, err := s.clientOpen(ctx, tx, target.OrderID, action.Actor)
		if err != nil {
			return err
		}
		draft, err := getDraft(ctx, tx, order.ID, target.DraftID)
		if err != nil {
			return err
		}
		alreadyUsed, err := tx.HasClientReply(ctx, action.Actor, action.EventKey)
		if err != nil {
			return err
		}
		if alreadyUsed {
			label = repeated
			return nil
		}
		if err := checkOffer(draft, target.Version); err != nil {
			return err
		}
		rows, err := tx.ExtraLines(ctx, order.ID, draft.ID)
		if err != nil {
			return err
		}
		var selected []Line
		details := Details{"draft_id": draft.ID, "master_approval_id": draft.Details.id("master_id"),
			"offer_version": target.Version, "offer_message_id": replyTo}
		switch label {
		case yes:
			if !draft.Details.flag("done") {
				if err := s.checkDraftQuantities(rows); err != nil {
					return err
				}
			}
		case partial:
			label = unclear
			if !draft.Details.flag("done") {
				if picked, err := s.selectedLines(rows, result.Selection); err == nil {
					label, selected = partialPreview, picked
					selectionData := make([]Details, 0, len(result.Selection))
					for _, item := range result.Selection {
						selectionData = append(selectionData, Details{"line_id": item.LineID, "quantity": fixedDecimal(item.Quantity)})
					}
					details["selection"] = selectionData
				}
			}
		}
		details["classification"] = label
		mode := draft.Details.text("mode")
		var method *SavedMethod
		if mode == cardMode && label == yes {
			method, err = tx.SavedMethod(ctx, client.ID)
			if err != nil {
				return err
			}
		}
		evidence, err := s.addApproval(ctx, tx, order.ID, action, clientExtra, draft.amount(), details, nil)
		if err != nil {
			return err
		}
		if label == yes && mode == cardMode && (method == nil || cardKey(*method) != draft.Details.text("card")) {
			if err := offer(ctx, tx, order, client, draft, rows, nil, ""); err != nil {
				return err
			}
			label = reoffered
			return audit(ctx, tx, order.ID, "card_conditions_changed", true)
		}
		issue = label == yes && draft.Details.flag("done")
		if err := s.applyReply(ctx, tx, order, client, draft, rows, label, selected, evidence, method); err != nil {
			return err
		}
		return audit(ctx, tx, order.ID, "client_"+label, label == yes)
	})
	if err == nil && issue {
		_, err = s.Issue(ctx, target.OrderID, target.DraftID)
	}
	return label, err
}

func (s *Service) applyReply(ctx context.Context, tx Tx, order Order, client Client, draft *Approval, rows []Line, label string, selected []Line, evidence Approval, method *SavedMethod) error {
	finished := draft.Details.flag("done")
	switch {
	case label == yes:
		mode := draft.Details.text("mode")
		details := maps.Clone(evidence.Details)
		details["mode"], details["payment_method_id"] = mode, nil
		if method != nil {
			details["payment_method_id"] = method.ID
		}
		if err := tx.UpdateApprovalDetails(ctx, evidence.ID, details); err != nil {
			return err
		}
		if err := accept(ctx, tx, draft, rows, evidence.ID, mode); err != nil {
			return err
		}
		if !finished {
			return ready(ctx, tx, order, draft)
		}
		return nil
	case label == no:
		return decline(ctx, tx, order, draft, rows, evidence.ID, finished)
	case label == partialPreview:
		return tell(ctx, tx, order.ID, client.TGID, fmt.Sprintf("subset:%d", evidence.ID),
			fmt.Sprintf("Подтвердите новый состав допработ на %s.\n%s\n\nЧтобы сохранить текущую смету, воспользуйтесь её кнопками.", money(total(selected)), itemsText(selected)),
			[]noticeButton{{"Подтвердить состав", "x_subset", fmt.Sprint(evidence.ID)}}, "")
	case label == question:
		return tell(ctx, tx, order.ID, order.MasterTGID, fmt.Sprintf("question:%d", evidence.ID),
			"Вопрос клиента по допработам\n"+evidence.RawText,
			[]noticeButton{{"Ответить клиенту", "x_answer", fmt.Sprint(evidence.ID)}}, "")
	default:
		ref := OfferRef{order.ID, draft.ID, draft.Details.id("offer_version")}
		return tell(ctx, tx, order.ID, client.TGID, fmt.Sprintf("clarify:%d", evidence.ID),
			itemsText(rows)+"\n\n"+terms(draft)+"\nПодтвердите или откажитесь. Чтобы изменить смету, ответьте на это сообщение.",
			offerButtons(ref.target()), ref.target())
	}
}

func decline(ctx context.Context, tx Tx, order Order, draft *Approval, rows []Line, evidenceID int64, finished bool) error {
	state := paymentDeclined
	text := fmt.Sprintf("Клиент отказался от ссылки на оплату выполненных допработ (%s).", money(draft.amount()))
	var buttons []noticeButton
	if finished {
		target := OfferRef{OrderID: order.ID, DraftID: draft.ID, Version: draft.Details.id("offer_version")}
		buttons = []noticeButton{{"Запросить оплату снова", "x_reoffer", target.target()}}
	} else {
		state = declined
		text = fmt.Sprintf("Клиент отказался от допработ на %s.\n%s", money(draft.amount()), itemsText(rows))
		if err := updateLines(ctx, tx, rows, declined); err != nil {
			return err
		}
	}
	if err := changeState(ctx, tx, draft, state, nil); err != nil {
		return err
	}
	return tell(ctx, tx, order.ID, order.MasterTGID, fmt.Sprintf("decline:%d", evidenceID), text, buttons, "")
}

func (s *Service) selectedLines(rows []Line, picked []selection) ([]Line, error) {
	const invalid = FlowError("Выберите меньший состав из текущей сметы.")
	if !validSelection(picked, rows) {
		return nil, invalid
	}
	quantities := make(map[int64]decimal.Decimal, len(picked))
	for _, choice := range picked {
		quantities[choice.LineID] = choice.Quantity
	}
	lines := make([]Line, 0, len(picked))
	for _, row := range rows {
		qty, ok := quantities[row.ID]
		if !ok {
			continue
		}
		row.Quantity = qty
		row.Total = row.UnitPrice.Mul(qty).Round(2)
		lines = append(lines, row)
	}
	if !total(lines).LessThan(total(rows)) {
		return nil, invalid
	}
	if err := s.checkDraftQuantities(lines); err != nil {
		return nil, err
	}
	return lines, nil
}

func (s *Service) ConfirmSelection(ctx context.Context, orderID, previewID int64, action Action) (string, error) {
	outcome := partial
	err := s.store.InTx(ctx, func(tx Tx) error {
		order, _, err := s.clientOpen(ctx, tx, orderID, action.Actor)
		if err != nil {
			return err
		}
		evidence, err := tx.Approval(ctx, previewID)
		if err != nil {
			return err
		}
		const missing = FlowError("Предложенный состав не найден.")
		if evidence == nil || evidence.OrderID != order.ID || evidence.Actor != action.Actor || evidence.Type != clientExtra {
			return missing
		}
		switch evidence.Details.text("classification") {
		case partialPreview, partial:
		default:
			return missing
		}
		if evidence.Details.id("confirmed_message_id") != 0 {
			outcome = repeated
			return nil
		}
		if action.MessageID <= 0 || action.EventKey == "" {
			return missing
		}
		draft, err := getDraft(ctx, tx, order.ID, evidence.Details.id("draft_id"))
		if err != nil {
			return err
		}
		if err = checkOffer(draft, evidence.Details.id("offer_version")); err != nil {
			return err
		}
		if draft.Details.flag("done") {
			return missing
		}
		rows, err := tx.ExtraLines(ctx, order.ID, draft.ID)
		if err != nil {
			return err
		}
		raw, err := json.Marshal(evidence.Details["selection"])
		if err != nil {
			return err
		}
		var stored []struct {
			LineID   int64           `json:"line_id"`
			Quantity json.RawMessage `json:"quantity"`
		}
		if json.Unmarshal(raw, &stored) != nil {
			return missing
		}
		picked := make([]selection, 0, len(stored))
		for _, item := range stored {
			qty, ok := decodeQuantity(item.Quantity)
			if !ok {
				return missing
			}
			picked = append(picked, selection{item.LineID, qty})
		}
		lines, err := s.selectedLines(rows, picked)
		if err != nil {
			return err
		}
		details := maps.Clone(evidence.Details)
		details["classification"], details["confirmed_message_id"], details["confirmed_event_key"] = partial, action.MessageID, action.EventKey
		details["confirmed_at"] = s.now().Format(time.RFC3339Nano)
		if err = tx.UpdateApprovalDetails(ctx, evidence.ID, details); err != nil {
			return err
		}
		if err = s.revise(ctx, tx, order, draft, rows, *evidence, lines); err != nil {
			return err
		}
		return audit(ctx, tx, order.ID, "client_partial_confirmed", true)
	})
	return outcome, err
}

func (s *Service) revise(ctx context.Context, tx Tx, order Order, draft *Approval, rows []Line, evidence Approval, lines []Line) error {
	if err := changeState(ctx, tx, draft, revised, nil); err != nil {
		return err
	}
	if err := updateLines(ctx, tx, rows, declined); err != nil {
		return err
	}
	for i := range lines {
		lines[i].ID, lines[i].ApprovalID, lines[i].Status = 0, 0, proposed
	}
	child, err := s.saveDraft(ctx, tx, order.ID, evidence.sourceAction(fmt.Sprintf("partial:%d", evidence.ID)), lines,
		draft.Details.text("finding"), draft.ID)
	if err != nil {
		return err
	}
	return tell(ctx, tx, order.ID, order.MasterTGID, fmt.Sprintf("partial:%d", child.ID),
		fmt.Sprintf("Клиент подтвердил новый состав допработ. Проверьте обновлённую смету на %s.\n%s", money(child.amount()), itemsText(lines)),
		[]noticeButton{{"Подтвердить смету", "x_confirm", fmt.Sprint(child.ID)}}, "")
}

func getQuestion(ctx context.Context, tx Tx, orderID, questionID int64) (*Approval, error) {
	a, err := tx.Approval(ctx, questionID)
	if err != nil {
		return nil, err
	}
	if a == nil || a.OrderID != orderID || a.Type != clientExtra || a.Details.text("classification") != question {
		return nil, FlowError("Вопрос не найден.")
	}
	return a, nil
}

func (s *Service) CheckQuestion(ctx context.Context, orderID, questionID, actor int64) error {
	return s.store.InTx(ctx, func(tx Tx) error {
		if _, err := s.masterOpen(ctx, tx, orderID, actor); err != nil {
			return err
		}
		_, err := getQuestion(ctx, tx, orderID, questionID)
		return err
	})
}

func (s *Service) Answer(ctx context.Context, orderID, questionID int64, action Action) error {
	return s.store.InTx(ctx, func(tx Tx) error {
		if _, err := s.masterOpen(ctx, tx, orderID, action.Actor); err != nil {
			return err
		}
		asked, err := getQuestion(ctx, tx, orderID, questionID)
		if err != nil {
			return err
		}
		action.EventKey = fmt.Sprintf("question:%d", asked.ID)
		previous, err := tx.ApprovalForEvent(ctx, orderID, answerType, action.EventKey)
		if err != nil || previous != nil {
			return err
		}
		if _, err := s.addApproval(ctx, tx, orderID, action, answerType, asked.amount(), Details{"question_id": asked.ID}, nil); err != nil {
			return err
		}
		if err := tell(ctx, tx, orderID, asked.Actor, fmt.Sprintf("answer:%d", asked.ID), "Мастер ответил по допработам\n"+action.Text, nil, ""); err != nil {
			return err
		}
		return audit(ctx, tx, orderID, "question_answered", true)
	})
}
