package claims

import (
	"context"
	"encoding/json"
	"fmt"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"unicode"
	"unicode/utf8"
)

const (
	pageSize       = 8
	complaintState = "ClaimInput:complaint"
	orderState     = "ClaimInput:order"
	visitState     = "ClaimInput:visit_time"
	intakeKey      = "claim_intake"
	confirmKey     = "claim_confirmation"
	visitKey       = "visit_claim_id"
	editorKey      = "claim_editor"
)

type claimAction struct {
	verb    string
	ref     int64
	version int
	value   int64
}

func unpackAction(data string) (claimAction, bool) {
	parts := strings.Split(data, ":")
	if len(parts) != 5 || parts[0] != "claim" {
		return claimAction{}, false
	}
	ref, refErr := strconv.ParseInt(parts[2], 10, 64)
	version, versionErr := strconv.Atoi(parts[3])
	value, valueErr := strconv.ParseInt(parts[4], 10, 64)
	return claimAction{parts[1], ref, version, value}, refErr == nil && versionErr == nil && valueErr == nil
}

func button(text, verb string, ref int64, version int, value int64) Button {
	return Button{Text: text, CallbackData: fmt.Sprintf("claim:%s:%d:%d:%d", verb, ref, version, value)}
}

type claimIntake struct {
	Text      string `json:"text"`
	MessageID int64  `json:"message_id"`
}

type claimEditor struct {
	Ref     int64 `json:"ref"`
	Version int   `json:"version"`
	Indexes []int `json:"indexes"`
}

// OtherDialogActive mirrors claim_text_available's optional predicate.
type OtherDialogActive func(context.Context, Message, Session) (bool, error)

type bot struct {
	service   *Service
	messenger Messenger
	other     OtherDialogActive
	awaiting  func(context.Context, int64) (bool, error)
}

// RegisterBot mirrors register_claims and registers the owner's
// reconcile_refund command from bot/owner.py. Register that command once.
func RegisterBot(router Router, service *Service, messenger Messenger, other OtherDialogActive, awaiting func(context.Context, int64) (bool, error)) {
	b := bot{service: service, messenger: messenger, other: other, awaiting: awaiting}
	router.OnCommand("claim", b.command)
	router.OnCommand("reconcile_refund", b.reconcileExternal)
	router.OnText(b.text)
	router.OnCallback("claim", b.callback)
}

func (b bot) command(ctx context.Context, msg Message, args string, session Session) error {
	if args == "" {
		session.SetState(complaintState)
		return b.messenger.Send(ctx, msg.ChatID, "Опишите проблему обычным сообщением. Если знаете номер заказа, укажите его.", nil)
	}
	_, err := b.start(ctx, msg, session, args, true)
	return err
}

func (b bot) business(ctx context.Context) (*Business, error) {
	var business *Business
	err := b.service.store.Transaction(ctx, func(tx Tx) error {
		var err error
		business, err = mustRow(tx.Business(b.service.businessID, false))
		return err
	})
	return business, err
}

func (b bot) text(ctx context.Context, msg Message, session Session) (bool, error) {
	if msg.Text == "" || strings.HasPrefix(msg.Text, "/") {
		return false, nil
	}
	switch session.State() {
	case complaintState, orderState:
		return b.start(ctx, msg, session, msg.Text, true)
	case visitState:
		return true, b.visitTime(ctx, msg, session)
	case "":
	default:
		return false, nil
	}
	if b.other != nil {
		active, err := b.other(ctx, msg, session)
		if active || err != nil {
			return false, err
		}
	}
	business, err := b.business(ctx)
	if err != nil {
		return false, err
	}
	if slices.Contains(business.OwnerIDs, msg.Actor) || slices.Contains(business.MasterIDs, msg.Actor) {
		return false, nil
	}
	if msg.ReplyToMessageID == 0 && complaintIntent(msg.Text) {
		return b.start(ctx, msg, session, msg.Text, false)
	}
	if b.awaiting != nil {
		awaiting, err := b.awaiting(ctx, msg.Actor)
		if err != nil {
			return true, err
		}
		if awaiting {
			return true, b.messenger.Send(ctx, msg.ChatID, "Ответьте на актуальную смету допработ или нажмите в ней кнопку «Написать ответ».", nil)
		}
	}
	orders, err := b.service.store.ClientOrders(ctx, b.service.businessID, msg.Actor)
	if err != nil || len(orders) == 0 {
		return false, err
	}
	session.Set(confirmKey, claimIntake{Text: msg.Text, MessageID: msg.ID})
	return true, b.messenger.Send(ctx, msg.ChatID, "Хотите сообщить о проблеме с заказом? Подтвердите отправку или используйте /claim.",
		Keyboard{{button("Отправить претензию", "intake", msg.ID, 0, 0)}})
}

const complaintSpace = `[\s\p{Z}\x{0085}\x{001C}-\x{001F}]+`
const symptomPattern = `(?:стучит|теч[её]т|глохнет|не` + complaintSpace + `работает)`

var complaintPhrase = regexp.MustCompile(`(?i)(?:` + symptomPattern + complaintSpace + `после` + complaintSpace + `ремонта|` +
	`(?:снова|опять)` + complaintSpace + symptomPattern + `|появил(?:ся|ась)` + complaintSpace + `(?:стук|течь)|` +
	`прошу` + complaintSpace + `вернуть|верните` + complaintSpace + `деньги)`)
var afterRepair = regexp.MustCompile(`(?i)после` + complaintSpace + `ремонта`)
var symptom = regexp.MustCompile(`(?i)` + symptomPattern)

func wordRune(r rune) bool { return unicode.IsLetter(r) || unicode.IsNumber(r) || r == '_' }

func wholePhrase(text string, start, end int) bool {
	before, _ := utf8.DecodeLastRuneInString(text[:start])
	after, _ := utf8.DecodeRuneInString(text[end:])
	return !wordRune(before) && !wordRune(after)
}

func complaintIntent(text string) bool {
	for _, match := range complaintPhrase.FindAllStringIndex(text, -1) {
		if wholePhrase(text, match[0], match[1]) {
			return true
		}
	}
	for _, repair := range afterRepair.FindAllStringIndex(text, -1) {
		before, _ := utf8.DecodeLastRuneInString(text[:repair[0]])
		if wordRune(before) {
			continue
		}
		rest, _, _ := strings.Cut(text[repair[1]:], "\n")
		for _, match := range symptom.FindAllStringIndex(rest, -1) {
			start, end := repair[1]+match[0], repair[1]+match[1]
			if utf8.RuneCountInString(rest[:match[0]]) <= 100 && wholePhrase(text, start, end) &&
				!strings.HasSuffix(strings.ToLower(text[:start]), "не ") {
				return true
			}
		}
	}
	return false
}

func (b bot) start(ctx context.Context, msg Message, session Session, complaint string, explicit bool) (bool, error) {
	choices, err := b.service.Choices(ctx, msg.Actor, complaint)
	if err != nil {
		return true, err
	}
	if len(choices) == 0 {
		if explicit {
			return true, b.messenger.Send(ctx, msg.ChatID, "Откройте заказ по ссылке сервиса и отправьте описание проблемы.", nil)
		}
		return false, nil
	}
	session.Set(intakeKey, nil)
	if len(choices) == 1 {
		err := b.submit(ctx, msg.ChatID, choices[0].ID, msg.Actor, msg.ID, complaint)
		if err == nil && (session.State() == complaintState || session.State() == orderState) {
			session.SetState("")
		}
		return true, err
	}
	session.SetState(orderState)
	session.Set(intakeKey, claimIntake{Text: complaint, MessageID: msg.ID})
	return true, b.messenger.Send(ctx, msg.ChatID, "По какому заказу возникла проблема?", orderButtons(choices, msg.ID, 0))
}

func (b bot) submit(ctx context.Context, chatID, orderID, actor, source int64, complaint string) error {
	action := HumanAction{Actor: actor, MessageID: source, EventKey: fmt.Sprintf("msg:%d", source), Text: complaint}
	id, err := b.service.Submit(ctx, orderID, action)
	if err != nil {
		return err
	}
	return b.acknowledge(ctx, chatID, id, orderID)
}
func (b bot) acknowledge(ctx context.Context, chatID, id, orderID int64) error {
	return b.messenger.Send(ctx, chatID, fmt.Sprintf("Претензия №%d по заказу №%d передана на рассмотрение.", id, orderID), nil)
}

func navigation(verb string, ref int64, version int, page int64, count int) Keyboard {
	var row []Button
	if page > 0 {
		row = append(row, button("←", verb, ref, version, page-1))
	}
	if page < int64((count+pageSize-1)/pageSize)-1 {
		row = append(row, button("→", verb, ref, version, page+1))
	}
	if len(row) == 0 {
		return nil
	}
	return Keyboard{row}
}

func pageBounds(page int64, count int) (start, end int, ok bool) {
	if page < 0 || count == 0 || page > int64((count-1)/pageSize) {
		return 0, 0, false
	}
	start = int(page) * pageSize
	return start, min(start+pageSize, count), true
}

func orderButtons(choices []OrderChoice, source, page int64) Keyboard {
	start, end, _ := pageBounds(page, len(choices))
	var rows Keyboard
	for _, choice := range choices[start:end] {
		label := fmt.Sprintf("№%d · %s", choice.ID, truncate(choice.Asset, 42))
		rows = append(rows, []Button{button(label, "order", source, 0, choice.ID)})
	}
	return append(rows, navigation("orders", source, 0, page, len(choices))...)
}

func (b bot) callback(ctx context.Context, cb Callback, session Session) (bool, error) {
	action, ok := unpackAction(cb.Data)
	if !ok {
		return false, nil
	}
	switch action.verb {
	case "intake":
		return true, b.confirmIntake(ctx, cb, action.ref, session)
	case "visit", "suggest_visit":
		return true, b.visit(ctx, cb, action, session)
	case "order", "orders":
		return true, b.selectOrder(ctx, cb, action, session)
	case "edit", "toggle", "lines", "save":
		return true, b.editRefund(ctx, cb, action, session)
	case "payments", "pay":
		return true, b.selectPayment(ctx, cb, action)
	case "approve", "exception", "reject":
		return true, b.decide(ctx, cb, action)
	default:
		return false, nil
	}
}

func (b bot) confirmIntake(ctx context.Context, cb Callback, source int64, session Session) error {
	var pending claimIntake
	if !session.Get(confirmKey, &pending) || pending.MessageID != source {
		existing, err := b.service.ExistingSubmission(ctx, cb.Actor, fmt.Sprintf("msg:%d", source))
		if err != nil {
			return err
		}
		if existing == nil {
			return FlowError("Запрос устарел. Для претензии отправьте /claim и описание проблемы.")
		}
		if err := b.messenger.AnswerCallback(ctx, cb.ID); err != nil {
			return err
		}
		return b.acknowledge(ctx, cb.Message.ChatID, existing.ID, existing.OrderID)
	}
	if err := b.messenger.AnswerCallback(ctx, cb.ID); err != nil {
		return err
	}
	message := cb.Message
	message.Actor, message.ID = cb.Actor, source
	_, err := b.start(ctx, message, session, pending.Text, true)
	if err == nil {
		session.Set(confirmKey, nil)
	}
	return err
}

func (b bot) visit(ctx context.Context, cb Callback, action claimAction, session Session) error {
	text := "Мастер получил запрос и предложит время здесь."
	if action.verb == "visit" {
		if err := b.service.RequestVisit(ctx, action.ref, cb.Actor); err != nil {
			return err
		}
	} else {
		if err := b.service.SuggestVisit(ctx, action.ref, cb.Actor, nil); err != nil {
			return err
		}
		session.SetState(visitState)
		session.Set(visitKey, action.ref)
		text = "Напишите, когда клиент может приехать на повторный осмотр."
	}
	if err := b.messenger.AnswerCallback(ctx, cb.ID); err != nil {
		return err
	}
	return b.messenger.Send(ctx, cb.Message.ChatID, text, nil)
}

func (b bot) visitTime(ctx context.Context, msg Message, session Session) error {
	var claimID int64
	session.Get(visitKey, &claimID)
	action := HumanAction{Actor: msg.Actor, MessageID: msg.ID, EventKey: fmt.Sprintf("msg:%d", msg.ID), Text: msg.Text}
	if err := b.service.SuggestVisit(ctx, claimID, msg.Actor, &action); err != nil {
		return err
	}
	session.SetState("")
	session.Set(visitKey, nil)
	return b.messenger.Send(ctx, msg.ChatID, "Предложение отправлено клиенту.", nil)
}

func (b bot) selectOrder(ctx context.Context, cb Callback, action claimAction, session Session) error {
	var intake claimIntake
	if !session.Get(intakeKey, &intake) || intake.MessageID != action.ref {
		if action.verb == "order" {
			existing, err := b.service.ExistingSubmission(ctx, cb.Actor, fmt.Sprintf("msg:%d", action.ref))
			if err != nil {
				return err
			}
			if existing != nil {
				if err = b.messenger.AnswerCallback(ctx, cb.ID); err != nil {
					return err
				}
				return b.acknowledge(ctx, cb.Message.ChatID, existing.ID, existing.OrderID)
			}
		}
		return FlowError("Список заказов устарел. Отправьте описание проблемы снова.")
	}
	choices, err := b.service.Choices(ctx, cb.Actor, intake.Text)
	if err != nil {
		return err
	}
	if action.verb == "orders" {
		if _, _, ok := pageBounds(action.value, len(choices)); !ok {
			return FlowError("Страница заказов недоступна.")
		}
		if err := b.messenger.AnswerCallback(ctx, cb.ID); err != nil {
			return err
		}
		return b.messenger.EditKeyboard(ctx, cb.Message.ChatID, cb.Message.ID, orderButtons(choices, intake.MessageID, action.value))
	}
	if !slices.ContainsFunc(choices, func(choice OrderChoice) bool { return choice.ID == action.value }) {
		return FlowError("Заказ не найден среди ваших заказов.")
	}
	if err := b.messenger.AnswerCallback(ctx, cb.ID); err != nil {
		return err
	}
	if err := b.submit(ctx, cb.Message.ChatID, action.value, cb.Actor, intake.MessageID, intake.Text); err != nil {
		return err
	}
	session.Set(intakeKey, nil)
	if session.State() == orderState {
		session.SetState("")
	}
	return nil
}

func callbackAction(cb Callback, label string) HumanAction {
	return HumanAction{Actor: cb.Actor, MessageID: cb.Message.ID, EventKey: "cb:" + cb.ID, Text: label}
}

func editCard(items []json.RawMessage, selected []int, ref int64, version int, page int64) (Keyboard, error) {
	start, end, _ := pageBounds(page, len(items))
	var rows Keyboard
	for index := start; index < end; index++ {
		var row Fields
		if err := json.Unmarshal(items[index], &row); err != nil {
			return nil, err
		}
		amount, err := parseDecimal(field[string](field[Fields](row, "amount"), "value"))
		if err != nil {
			return nil, err
		}
		amount *= Money(field[int64](row, "quantity"))
		mark := "○ "
		if slices.Contains(selected, index) {
			mark = "✓ "
		}
		label := fmt.Sprintf("%s%d. %s · %s", mark, index+1, truncate(field[string](row, "description"), 32), formatMoney(amount))
		rows = append(rows, []Button{button(label, "toggle", ref, version, int64(index))})
	}
	rows = append(rows, navigation("lines", ref, version, page, len(items))...)
	return append(rows, []Button{button("Сохранить выбор", "save", ref, version, 0)}), nil
}

func (b bot) editRefund(ctx context.Context, cb Callback, action claimAction, session Session) error {
	items, selected, err := b.service.Editable(ctx, action.ref, cb.Actor, action.version)
	if err != nil {
		return err
	}
	if action.verb == "edit" {
		session.Set(editorKey, claimEditor{action.ref, action.version, selected})
		if err := b.messenger.AnswerCallback(ctx, cb.ID); err != nil {
			return err
		}
		markup, err := editCard(items, selected, action.ref, action.version, 0)
		if err != nil {
			return err
		}
		return b.messenger.Send(ctx, cb.Message.ChatID, "Выберите позиции для возврата целиком.", markup)
	}
	var editor claimEditor
	if !session.Get(editorKey, &editor) || editor.Ref != action.ref || editor.Version != action.version {
		return FlowError("Откройте редактор из актуальной карточки претензии.")
	}
	if action.verb == "save" {
		if err := b.messenger.AnswerCallback(ctx, cb.ID); err != nil {
			return err
		}
		if err := b.service.Change(ctx, action.ref, action.version, callbackAction(cb, "Изменить состав возврата"), editor.Indexes); err != nil {
			return err
		}
		session.Set(editorKey, nil)
		return b.messenger.EditKeyboard(ctx, cb.Message.ChatID, cb.Message.ID, nil)
	}
	page := action.value
	if action.verb == "toggle" {
		if action.value < 0 || action.value >= int64(len(items)) {
			return FlowError("Позиция не найдена.")
		}
		index := int(action.value)
		if existing := slices.Index(editor.Indexes, index); existing >= 0 {
			editor.Indexes = slices.Delete(editor.Indexes, existing, existing+1)
		} else {
			editor.Indexes = append(editor.Indexes, index)
			slices.Sort(editor.Indexes)
		}
		session.Set(editorKey, editor)
		page = action.value / pageSize
	}
	if _, _, ok := pageBounds(page, len(items)); !ok {
		return FlowError("Страница позиций недоступна.")
	}
	if err := b.messenger.AnswerCallback(ctx, cb.ID); err != nil {
		return err
	}
	markup, err := editCard(items, editor.Indexes, action.ref, action.version, page)
	if err != nil {
		return err
	}
	return b.messenger.EditKeyboard(ctx, cb.Message.ChatID, cb.Message.ID, markup)
}

func (b bot) decide(ctx context.Context, cb Callback, action claimAction) error {
	if err := b.messenger.AnswerCallback(ctx, cb.ID); err != nil {
		return err
	}
	status := "Решение принято."
	if action.verb == "reject" {
		if err := b.service.Reject(ctx, action.ref, action.version, callbackAction(cb, "Отклонить предложение")); err != nil {
			return err
		}
		status = "Предложение отклонено."
	} else {
		exception := action.verb == "exception"
		label := "Подтвердить предложение"
		if exception {
			label = "Подтвердить с исключением по сроку гарантии"
		}
		if _, err := b.service.Approve(ctx, action.ref, action.version, callbackAction(cb, label), exception, &action.value); err != nil {
			return err
		}
	}
	if err := b.messenger.EditKeyboard(ctx, cb.Message.ChatID, cb.Message.ID, nil); err != nil {
		return err
	}
	return b.messenger.Send(ctx, cb.Message.ChatID, status, nil)
}

func (b bot) selectPayment(ctx context.Context, cb Callback, action claimAction) error {
	if err := b.messenger.AnswerCallback(ctx, cb.ID); err != nil {
		return err
	}
	if action.verb == "pay" {
		label := fmt.Sprintf("Выбрать платёж №%d", action.value)
		if err := b.service.SelectPayment(ctx, action.ref, action.version, callbackAction(cb, label), action.value); err != nil {
			return err
		}
		if err := b.messenger.EditKeyboard(ctx, cb.Message.ChatID, cb.Message.ID, nil); err != nil {
			return err
		}
		return b.messenger.Send(ctx, cb.Message.ChatID, "Платёж выбран. Откройте свежую карточку и выберите позиции.", nil)
	}
	choices, err := b.service.PaymentChoices(ctx, action.ref, cb.Actor, action.version)
	if err != nil {
		return err
	}
	if len(choices) == 0 {
		return b.messenger.Send(ctx, cb.Message.ChatID, "По этому заказу нет успешных платежей.", nil)
	}
	start, end, ok := pageBounds(action.value, len(choices))
	if !ok {
		return FlowError("Страница платежей недоступна.")
	}
	var rows Keyboard
	for _, choice := range choices[start:end] {
		rows = append(rows, []Button{button(choice.Label, "pay", action.ref, action.version, choice.ID)})
	}
	rows = append(rows, navigation("payments", action.ref, action.version, action.value, len(choices))...)
	return b.messenger.Send(ctx, cb.Message.ChatID, "Выберите платёж для возврата:", rows)
}

func (b bot) reconcileExternal(ctx context.Context, msg Message, args string, _ Session) error {
	business, err := b.business(ctx)
	if err != nil {
		return err
	}
	if !slices.Contains(business.OwnerIDs, msg.Actor) {
		return FlowError("Сверка доступна владельцу этого сервиса.")
	}
	const formatError = FlowError("Формат: /reconcile_refund номер_платежа ID_возврата 1,2")
	parts := strings.Fields(args)
	if len(parts) != 3 || truncate(parts[1], 128) != parts[1] {
		return formatError
	}
	numbers := append([]string{parts[0]}, strings.Split(parts[2], ",")...)
	if len(numbers) > 101 {
		return formatError
	}
	var indexes []int
	var paymentID int64
	for index, value := range numbers {
		if value == "" || len(value) > 9 || strings.IndexFunc(value, func(r rune) bool { return r < '0' || r > '9' }) >= 0 {
			return formatError
		}
		parsed, err := strconv.Atoi(value)
		if err != nil {
			return formatError
		}
		if index == 0 {
			paymentID = int64(parsed)
		} else {
			indexes = append(indexes, parsed-1)
		}
	}
	action := HumanAction{Actor: msg.Actor, MessageID: msg.ID, EventKey: strconv.FormatInt(msg.ID, 10), Text: msg.Text}
	if err := b.service.guard.ReconcileExternalRefund(ctx, business.ID, paymentID, parts[1], indexes, action); err != nil {
		return err
	}
	return b.messenger.Send(ctx, msg.ChatID, "Позиции внешнего возврата записаны. Можно вернуться к претензии.", nil)
}
