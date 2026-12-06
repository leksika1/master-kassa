package extrawork

import (
	"context"
	"fmt"
	"maps"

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
		mode := draft.Details.text("mode")
		var method *SavedMethod
		if mode == cardMode && label == yes {
			method, err = tx.SavedMethod(ctx, client.ID)
			if err != nil {
				return err
			}
		}
		evidence, err := s.addApproval(ctx, tx, order.ID, action, clientExtra, draft.amount(), Details{
			"draft_id": draft.ID, "master_approval_id": draft.Details.id("master_id"),
			"classification": label, "offer_version": target.Version, "offer_message_id": replyTo,
		}, nil)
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
		if err := s.applyReply(ctx, tx, order, client, draft, rows, result, evidence, method); err != nil {
			return err
		}
		return audit(ctx, tx, order.ID, "client_"+label, label == yes)
	})
	if err == nil && issue {
		_, err = s.Issue(ctx, target.OrderID, target.DraftID)
	}
	return label, err
}

func (s *Service) applyReply(ctx context.Context, tx Tx, order Order, client Client, draft *Approval, rows []Line, result classification, evidence Approval, method *SavedMethod) error {
	finished := draft.Details.flag("done")
	switch {
	case result.Label == yes:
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
	case result.Label == no:
		return decline(ctx, tx, order, draft, rows, evidence.ID, finished)
	case result.Label == partial && !finished:
		return s.revise(ctx, tx, order, draft, rows, evidence, result.Selection)
	case result.Label == question:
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
	if !finished {
		state = declined
		text = fmt.Sprintf("Клиент отказался от допработ на %s.\n%s", money(draft.amount()), itemsText(rows))
		if err := updateLines(ctx, tx, rows, declined); err != nil {
			return err
		}
	}
	if err := changeState(ctx, tx, draft, state, nil); err != nil {
		return err
	}
	return tell(ctx, tx, order.ID, order.MasterTGID, fmt.Sprintf("decline:%d", evidenceID), text, nil, "")
}

func (s *Service) revise(ctx context.Context, tx Tx, order Order, draft *Approval, rows []Line, evidence Approval, picked []selection) error {
	quantities := make(map[int64]decimal.Decimal, len(picked))
	selectionData := make([]Details, 0, len(picked))
	for _, item := range picked {
		quantities[item.LineID] = item.Quantity
		selectionData = append(selectionData, Details{"line_id": item.LineID, "quantity": fixedDecimal(item.Quantity)})
	}
	lines := make([]Line, 0, len(picked))
	for _, row := range rows {
		qty, ok := quantities[row.ID]
		if !ok {
			continue
		}
		if !s.allowsQuantity(row.Code, qty) {
			return FlowError(fmt.Sprintf("Недопустимое количество для «%s».", row.Code))
		}
		row.Total = row.UnitPrice.Mul(qty).Round(2)
		if !row.Total.IsPositive() {
			return FlowError("Стоимость оставшейся позиции меньше копейки. Уточните количество.")
		}
		row.ID, row.ApprovalID, row.Status, row.Quantity = 0, 0, proposed, qty
		lines = append(lines, row)
	}
	details := maps.Clone(evidence.Details)
	details["selection"] = selectionData
	if err := tx.UpdateApprovalDetails(ctx, evidence.ID, details); err != nil {
		return err
	}
	if err := changeState(ctx, tx, draft, revised, nil); err != nil {
		return err
	}
	if err := updateLines(ctx, tx, rows, declined); err != nil {
		return err
	}
	child, err := s.saveDraft(ctx, tx, order.ID, evidence.sourceAction(fmt.Sprintf("partial:%d", evidence.ID)), lines,
		draft.Details.text("finding"), draft.ID)
	if err != nil {
		return err
	}
	return tell(ctx, tx, order.ID, order.MasterTGID, fmt.Sprintf("partial:%d", child.ID),
		fmt.Sprintf("Клиент предложил сократить допработы. Подтвердите обновлённую смету на %s.\n%s", money(child.amount()), itemsText(lines)),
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
