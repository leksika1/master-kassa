package bot

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/leksika1/master-kassa/go/internal/claims"
	"github.com/leksika1/master-kassa/go/internal/config"
	"github.com/leksika1/master-kassa/go/internal/db"
	"github.com/leksika1/master-kassa/go/internal/domain"
	"github.com/leksika1/master-kassa/go/internal/extrawork"
	"github.com/leksika1/master-kassa/go/internal/llm"
	"github.com/leksika1/master-kassa/go/internal/mcp"
	"github.com/leksika1/master-kassa/go/internal/ownerqa"
	"github.com/leksika1/master-kassa/go/internal/rules"
	"github.com/leksika1/master-kassa/go/internal/services"
	"github.com/shopspring/decimal"
)

func (r *Runtime) RegisterFeatures(ctx context.Context, settings config.Settings, chat *llm.Client) error {
	access, err := db.AccessSchema(ctx, r.Orders.DB)
	if err != nil {
		return err
	}
	catalog := r.Orders.Catalog
	business := int64(r.Orders.BusinessID)
	categories := make(map[string]string, len(catalog.Items))
	for _, i := range catalog.Items {
		categories[i.Code] = i.Category
	}
	warranty := make(map[string]claims.WarrantyRule, len(catalog.Warranty))
	for key, w := range catalog.Warranty {
		if w.Days != nil {
			warranty[key] = claims.WarrantyRule{Days: *w.Days, Conditions: w.Conditions, RefundCalculation: w.RefundCalculation}
		}
	}
	claimCatalog := claims.Catalog{ItemCategories: categories, Warranty: warranty}
	if threshold := catalog.Business.OwnerRefundThreshold; threshold != nil {
		claimCatalog.OwnerRefundThreshold = services.ClaimMoney(threshold.Decimal)
	}

	var extraLLM extrawork.LLM
	var claimLLM claims.LLM
	var ownerLLM ownerqa.LLM
	if chat != nil {
		extraLLM = extraChat{chat}
		claimLLM = claimChat{chat}
		ownerLLM = ownerChat{chat}
	}
	provider := featureReader{r.Billing.Guard}
	f := &featureRoutes{botID: r.BotID, sessions: make(map[int64]*featureSession),
		commands: make(map[string]featureCommand), callbacks: make(map[string]featureCallback)}
	r.features = f
	extra := extrawork.New(business, services.ExtraStore{Orders: r.Orders}, extraGuard{r.Billing.Guard}, estimateAdapter{r.Orders}, estimateAdapter{r.Orders}, extraLLM, nil)
	extrawork.Register(extraRouter{f}, extra, extraMessenger{r.API}, featureVoice{r})
	extrawork.RegisterPoller(extraWorker{r}, extra)
	claimService := claims.New(business, claimCatalog, services.ClaimStore{DB: r.Orders.DB}, services.ClaimGuard{Guard: r.Billing.Guard},
		claimReader{provider}, claimLLM, nil)
	claims.RegisterBot(claimRouter{f}, claimService, claimMessenger{r.API}, nil, func(ctx context.Context, actor int64) (bool, error) {
		return (services.ExtraStore{Orders: r.Orders}).HasAwaitingOffer(ctx, business, actor)
	})
	claims.RegisterPoller(r.Poller, claimService)
	qa := ownerqa.New(ownerqa.NewPostgresStore(r.Orders.DB, access), business, categories, ownerReader{provider}, ownerLLM, ownerMessenger{r.API}, featureVoice{r}, nil)
	ownerqa.Register(f, qa)
	sendAt, _ := time.Parse("15:04:05", settings.OwnerDigestTime)
	if sendAt.IsZero() {
		sendAt, _ = time.Parse("15:04", settings.OwnerDigestTime)
	}
	schedule := time.Duration(sendAt.Hour())*time.Hour + time.Duration(sendAt.Minute())*time.Minute + time.Duration(sendAt.Second())*time.Second
	ownerqa.RegisterPoller(ownerWorker{r}, qa, settings.OwnerDigestEnabled, schedule)
	return nil
}

type estimateAdapter struct{ orders *services.Orders }

func (a estimateAdapter) Lookup(code string) (extrawork.CatalogItem, bool) {
	i, ok := a.orders.Catalog.ByCode[code]
	return extrawork.CatalogItem{Name: i.Name, Unit: i.Unit, PaymentSubject: i.PaymentSubject, Price: i.Price.Decimal, VATCode: i.VATCode}, ok && !i.Diagnostics
}
func (a estimateAdapter) AllowsQuantity(code string, q decimal.Decimal) bool {
	item, ok := a.orders.Catalog.ByCode[code]
	return !ok || item.AllowsQuantity(q)
}
func (a estimateAdapter) Parse(ctx context.Context, text string) (extrawork.ParsedEstimate, error) {
	parsed, err := a.orders.Parser.Parse(ctx, text, a.orders.Catalog)
	out := extrawork.ParsedEstimate{Unmatched: parsed.Unmatched}
	for _, i := range parsed.Items {
		out.Items = append(out.Items, extrawork.ParsedItem{Code: i.Code, SourcePhrase: i.Source, Quantity: i.Quantity, Confidence: i.Confidence})
	}
	return out, err
}

type extraGuard struct{ guard *rules.Guard }

func (g extraGuard) CreatePayment(ctx context.Context, c extrawork.Charge) (*extrawork.PaymentResult, error) {
	raw, err := json.Marshal(c.Receipt)
	if err != nil {
		return nil, err
	}
	var receipt domain.Receipt
	if err = db.Decode(raw, &receipt); err != nil {
		return nil, err
	}
	result, err := g.guard.CreatePayment(ctx, rules.Charge{OrderID: int(c.OrderID), ApprovalID: int(c.ApprovalID), MasterID: int(c.MasterApprovalID),
		Purpose: c.Purpose, Mode: c.Mode, Amount: c.Amount, Receipt: receipt})
	var v rules.Violation
	if errors.As(err, &v) {
		return nil, &extrawork.GuardViolation{Reason: string(v), Message: v.Error()}
	}
	if err != nil || result == nil {
		return nil, err
	}
	status, err := mcp.PaymentStatus(result)
	if err != nil {
		return nil, err
	}
	return &extrawork.PaymentResult{Status: status}, nil
}

type extraWorker struct{ r *Runtime }

func (w extraWorker) Tick(name string, tick func(context.Context) error) {
	w.r.Poller.OnTick(name, tick)
}
func (w extraWorker) PaymentHooks(purpose string, h extrawork.PaymentHooks) {
	p := w.r.Poller
	p.PaymentFailed = func(ctx context.Context, q pgx.Tx, o db.Order, c db.Client, p db.Operation) (bool, error) {
		if p.Purpose != purpose {
			return false, nil
		}
		return h.Failed(ctx, services.ExtraTx{Orders: w.r.Orders, Query: q}, services.ExtraOrder(o), services.ExtraClient(c), services.ExtraPayment(p))
	}
	p.PaymentSucceeded = func(ctx context.Context, q pgx.Tx, c db.Client, p db.Operation, payment mcp.Object) error {
		return h.Succeeded(ctx, services.ExtraTx{Orders: w.r.Orders, Query: q}, services.ExtraClient(c), services.ExtraPayment(p), payment)
	}
	p.PaymentReceipt = func(ctx context.Context, q pgx.Tx, o db.Order, c db.Client, p db.Operation) (bool, error) {
		if p.Purpose != purpose {
			return false, nil
		}
		return h.Receipt(ctx, services.ExtraTx{Orders: w.r.Orders, Query: q}, services.ExtraOrder(o), services.ExtraClient(c), services.ExtraPayment(p))
	}
}

type ownerWorker struct{ r *Runtime }

func (w ownerWorker) RegisterPeriodic(name string, d time.Duration, tick func(context.Context) error) {
	w.r.Poller.RegisterPeriodic(name, d, tick)
}
func (w ownerWorker) RegisterPaymentObservation(observe ownerqa.PaymentObserver) {
	w.r.Poller.Observe = func(op *db.Operation, status string, payment, checkout mcp.Object) {
		current := ownerqa.PaymentObservation{ProviderPaidAt: op.ProviderPaid, Result: op.Result}
		observe(&current, status, op.InvoiceID != "", payment, checkout)
		op.ProviderPaid, op.Result = current.ProviderPaidAt, current.Result
	}
}

type extraChat struct{ chat *llm.Client }

func (a extraChat) Complete(ctx context.Context, system string, request, schema json.RawMessage) (json.RawMessage, error) {
	tokens := 1536
	if strings.Contains(string(schema), `"reason"`) {
		tokens = 96
	}
	result, err := a.chat.CompleteWithTokens(ctx, system, string(request), schema, tokens)
	return json.RawMessage(result), err
}

type claimChat struct{ chat *llm.Client }

func (a claimChat) ToolTurn(ctx context.Context, messages []claims.ChatMessage, tools []claims.Tool) (claims.Turn, error) {
	text, calls, err := a.chat.ToolTurn(ctx, messages, tools)
	var out claims.Turn
	if text != nil {
		out.Content = *text
	}
	for _, data := range calls {
		var call claims.ToolCall
		if json.Unmarshal(data, &call) == nil && call.Type == "function" {
			out.Calls = append(out.Calls, call)
		}
	}
	return out, err
}

type ownerChat struct{ chat *llm.Client }

func (a ownerChat) ToolTurn(ctx context.Context, messages []ownerqa.ChatMessage, tools json.RawMessage) (ownerqa.Turn, error) {
	transcript, err := ownerTranscript(messages)
	if err != nil {
		return ownerqa.Turn{}, err
	}
	text, calls, err := a.chat.ToolTurn(ctx, transcript, tools)
	out := ownerqa.Turn{Content: text}
	for _, data := range calls {
		var call ownerqa.ToolCall
		if json.Unmarshal(data, &call) == nil && call.Type == "function" {
			out.Calls = append(out.Calls, call)
		}
	}
	return out, err
}

// Give the provider metric IDs only. The rendered values remain in the owner agent.
func ownerTranscript(messages []ownerqa.ChatMessage) ([]ownerqa.ChatMessage, error) {
	transcript := slices.Clone(messages)
	calls := make(map[string]string)
	for i, msg := range transcript {
		for _, call := range msg.ToolCalls {
			calls[call.ID] = call.Function.Name
		}
		if msg.Role != "tool" || msg.Content == nil {
			continue
		}
		var payload struct {
			Data    map[string]any  `json:"data"`
			Metrics json.RawMessage `json:"metrics"`
			Error   string          `json:"error"`
		}
		if err := db.Decode([]byte(*msg.Content), &payload); err != nil {
			return nil, err
		}
		if len(payload.Metrics) == 0 {
			continue
		}
		switch calls[msg.ToolCallID] {
		case "unpaid":
			delete(payload.Data, "orders")
		case "refunds_by_reason":
			delete(payload.Data, "reasons")
		case "revenue":
			buckets, _ := payload.Data["by_time"].(map[string]any)
			for _, value := range buckets {
				bucket, _ := value.(map[string]any)
				delete(bucket, "groups")
			}
		}
		decoder := json.NewDecoder(bytes.NewReader(payload.Metrics))
		if _, err := decoder.Token(); err != nil {
			return nil, err
		}
		ids := []string{}
		for decoder.More() {
			key, err := decoder.Token()
			if err != nil {
				return nil, err
			}
			id, ok := key.(string)
			if !ok {
				return nil, errors.New("invalid report metric")
			}
			ids = append(ids, id)
			if err = decoder.Decode(new(json.RawMessage)); err != nil {
				return nil, err
			}
		}
		raw, err := json.Marshal(map[string]any{"data": payload.Data, "metrics": ids})
		if err != nil {
			return nil, err
		}
		content := string(raw)
		transcript[i].Content = &content
	}
	return transcript, nil
}

type featureReader struct{ guard *rules.Guard }

func (r featureReader) get(ctx context.Context, tool, id string, order int64) (mcp.Object, error) {
	key := int(order)
	return r.guard.Read(ctx, tool, mcp.Object{"id": id}, &key)
}

type claimReader struct{ featureReader }

func claimFields(data mcp.Object, err error) (claims.Fields, error) {
	if err != nil {
		return nil, err
	}
	raw, err := json.Marshal(data)
	if err != nil {
		return nil, err
	}
	var value claims.Fields
	err = json.Unmarshal(raw, &value)
	return value, err
}
func (r claimReader) GetPayment(ctx context.Context, order int64, id string) (claims.Fields, error) {
	return claimFields(r.get(ctx, "get_payment", id, order))
}
func (r claimReader) GetRefund(ctx context.Context, order int64, id string) (claims.Fields, error) {
	return claimFields(r.get(ctx, "get_refund", id, order))
}
func (r claimReader) list(ctx context.Context, tool string, order int64, filter claims.ListFilter, cursor string) (claims.Fields, error) {
	args := mcp.Object{"limit": filter.Limit}
	for key, value := range map[string]string{"payment_id": filter.PaymentID, "refund_id": filter.RefundID,
		cursor: filter.Cursor, "created_at_gte": filter.CreatedAtGTE, "created_at_lte": filter.CreatedAtLTE} {
		if value != "" {
			args[key] = value
		}
	}
	id := int(order)
	return claimFields(r.guard.Read(ctx, tool, args, &id))
}
func (r claimReader) ListRefunds(ctx context.Context, order int64, f claims.ListFilter) (claims.Fields, error) {
	return r.list(ctx, "get_refunds_list", order, f, "next_cursor")
}
func (r claimReader) ListReceipts(ctx context.Context, order int64, f claims.ListFilter) (claims.Fields, error) {
	return r.list(ctx, "get_receipts", order, f, "cursor")
}

type ownerReader struct{ featureReader }

func (r ownerReader) GetPayment(ctx context.Context, id string, order int64) (mcp.Object, error) {
	return r.get(ctx, "get_payment", id, order)
}
func (r ownerReader) GetInvoice(ctx context.Context, id string, order int64) (mcp.Object, error) {
	return r.get(ctx, "get_invoice", id, order)
}
func (r ownerReader) GetRefund(ctx context.Context, id string, order int64) (mcp.Object, error) {
	return r.get(ctx, "get_refund", id, order)
}
func (r ownerReader) page(ctx context.Context, tool string, filters mcp.Object) (ownerqa.Page, error) {
	data, err := r.guard.Read(ctx, tool, filters, nil)
	if err != nil {
		return ownerqa.Page{}, err
	}
	items, err := mcp.Items(data)
	return ownerqa.Page{Items: items, NextCursor: data["next_cursor"]}, err
}
func (r ownerReader) GetPaymentsList(ctx context.Context, f mcp.Object) (ownerqa.Page, error) {
	return r.page(ctx, "get_payments_list", f)
}
func (r ownerReader) GetRefundsList(ctx context.Context, f mcp.Object) (ownerqa.Page, error) {
	return r.page(ctx, "get_refunds_list", f)
}
func (r ownerReader) GetReceipts(ctx context.Context, f mcp.Object) (ownerqa.Page, error) {
	return r.page(ctx, "get_receipts", f)
}

type featureVoice struct{ r *Runtime }

func (v featureVoice) Download(ctx context.Context, id string) (io.ReadCloser, error) {
	if err := llm.Admit(ctx); err != nil {
		return nil, err
	}
	data, err := v.r.API.download(ctx, id)
	if err != nil {
		return nil, err
	}
	return io.NopCloser(bytes.NewReader(data)), nil
}
func (v featureVoice) Transcribe(ctx context.Context, ogg io.Reader) (string, error) {
	data, err := io.ReadAll(io.LimitReader(ogg, 19_000_001))
	if err != nil {
		return "", err
	}
	return v.r.Speech.Transcribe(ctx, data)
}
func (v featureVoice) TranscribeVoice(ctx context.Context, id string) (string, error) {
	if err := llm.Admit(ctx); err != nil {
		return "", err
	}
	data, err := v.r.API.download(ctx, id)
	if err != nil {
		return "", err
	}
	return v.r.Speech.Transcribe(ctx, data)
}

type extraMessenger struct{ api *API }

func (m extraMessenger) Send(ctx context.Context, chat int64, text string, markup extrawork.Markup) (int64, error) {
	var controls any
	if markup.ForceReply || len(markup.InlineKeyboard) > 0 {
		controls = markup
	}
	sent, err := m.api.Send(ctx, chat, text, controls)
	return sent.ID, err
}
func (m extraMessenger) AnswerCallback(ctx context.Context, id string) error {
	return m.api.answer(ctx, id)
}

type claimMessenger struct{ api *API }

func claimMarkup(buttons claims.Keyboard) any {
	if buttons == nil {
		return nil
	}
	return map[string]any{"inline_keyboard": buttons}
}
func (m claimMessenger) Send(ctx context.Context, chat int64, text string, buttons claims.Keyboard) error {
	_, err := m.api.Send(ctx, chat, text, claimMarkup(buttons))
	return err
}
func (m claimMessenger) EditKeyboard(ctx context.Context, chat, id int64, buttons claims.Keyboard) error {
	if buttons == nil {
		buttons = claims.Keyboard{}
	}
	return m.api.call(ctx, "editMessageReplyMarkup", map[string]any{"chat_id": chat, "message_id": id, "reply_markup": claimMarkup(buttons)}, nil)
}
func (m claimMessenger) AnswerCallback(ctx context.Context, id string) error {
	return m.api.answer(ctx, id)
}

type ownerMessenger struct{ api *API }

func (m ownerMessenger) SendMessage(ctx context.Context, chat int64, text string) error {
	_, err := m.api.Send(ctx, chat, text, nil)
	var delay RetryAfter
	if errors.As(err, &delay) {
		return &ownerqa.DigestRejected{RetryAfter: time.Duration(delay)}
	}
	if errors.Is(err, errRejected) || errors.Is(err, errNotSent) {
		return &ownerqa.DigestRejected{}
	}
	return err
}

type featureCommand func(context.Context, *Message, string, *featureSession) error
type featureCallback func(context.Context, *Callback, []string, *featureSession) (bool, error)
type featureRoutes struct {
	botID      int64
	sessionsMu sync.Mutex
	sessions   map[int64]*featureSession
	commands   map[string]featureCommand
	callbacks  map[string]featureCallback
	extraText  []extrawork.MessageHandler
	claimText  []func(context.Context, claims.Message, claims.Session) (bool, error)
	owner      ownerqa.MessageHandler
}
type featureSession struct{ extra extrawork.Session }

func (s *featureSession) State() string         { return s.extra.State }
func (s *featureSession) SetState(state string) { s.extra.State = state }
func (s *featureSession) Get(key string, value any) bool {
	data, err := json.Marshal(s.extra.Data[key])
	return err == nil && string(data) != "null" && json.Unmarshal(data, value) == nil
}
func (s *featureSession) Set(key string, value any) {
	if value == nil {
		delete(s.extra.Data, key)
		return
	}
	if s.extra.Data == nil {
		s.extra.Data = make(extrawork.Details)
	}
	s.extra.Data[key] = value
}
func (f *featureRoutes) session(chat int64) *featureSession {
	f.sessionsMu.Lock()
	defer f.sessionsMu.Unlock()
	s := f.sessions[chat]
	if s == nil {
		s = &featureSession{}
		f.sessions[chat] = s
	}
	return s
}
func (f *featureRoutes) reset(chat int64) {
	f.sessionsMu.Lock()
	defer f.sessionsMu.Unlock()
	delete(f.sessions, chat)
}
func (f *featureRoutes) RegisterOwnerQA(h ownerqa.MessageHandler) { f.owner = h }
func (f *featureRoutes) ownerMessage(ctx context.Context, m *Message, command string, busy bool) error {
	message := ownerqa.Message{ActorID: m.From.ID, ChatID: m.Chat.ID, Command: command, HasState: busy}
	if m.Text != "" {
		message.Text = &m.Text
	}
	if m.Voice != nil {
		message.Voice = &ownerqa.Voice{FileID: m.Voice.FileID, Duration: time.Duration(m.Voice.Duration) * time.Second, FileSize: int64(m.Voice.FileSize)}
	}
	_, err := f.owner(ctx, message)
	return err
}
func (f *featureRoutes) text(ctx context.Context, m *Message) error {
	s := f.session(m.Chat.ID)
	defer f.prune(m.Chat.ID)
	for _, h := range f.extraText {
		ok, err := h(ctx, f.extraMessage(m, ""), &s.extra)
		if ok || err != nil {
			return err
		}
	}
	for _, h := range f.claimText {
		ok, err := h(ctx, claimMessage(m, m.From.ID), s)
		if ok || err != nil {
			return err
		}
	}
	return f.ownerMessage(ctx, m, "", s.State() != "")
}
func (f *featureRoutes) prune(chat int64) {
	f.sessionsMu.Lock()
	defer f.sessionsMu.Unlock()
	if s := f.sessions[chat]; s != nil && s.State() == "" && len(s.extra.Data) == 0 {
		delete(f.sessions, chat)
	}
}
func (f *featureRoutes) extraMessage(m *Message, args string) extrawork.Message {
	out := extrawork.Message{Actor: m.From.ID, ChatID: m.Chat.ID, ID: m.ID, Text: m.Text, CommandArgs: args}
	if m.ReplyTo != nil {
		out.ReplyTo = m.ReplyTo.ID
		if f.botID > 0 && m.ReplyTo.From != nil && m.ReplyTo.From.ID == f.botID && m.ReplyTo.ReplyMarkup != nil {
			for _, row := range m.ReplyTo.ReplyMarkup.Rows {
				for _, button := range row {
					if strings.HasPrefix(button.Callback, "mk:x_reply:") && out.OfferButton == "" {
						out.OfferButton = button.Callback
					}
				}
			}
		}
	}
	if m.Voice != nil {
		out.Voice = &extrawork.Voice{ID: m.Voice.FileID, DurationSeconds: m.Voice.Duration, SizeBytes: int64(m.Voice.FileSize)}
	}
	return out
}

type extraRouter struct{ f *featureRoutes }

func (a extraRouter) Command(name string, h extrawork.MessageHandler) {
	a.f.commands[name] = func(ctx context.Context, m *Message, args string, s *featureSession) error {
		_, err := h(ctx, a.f.extraMessage(m, args), &s.extra)
		return err
	}
}
func (a extraRouter) Message(h extrawork.MessageHandler) { a.f.extraText = append(a.f.extraText, h) }
func (a extraRouter) Callback(verbs []string, h extrawork.CallbackHandler) {
	for _, verb := range verbs {
		a.f.callbacks["mk:"+verb] = func(ctx context.Context, cb *Callback, parts []string, s *featureSession) (bool, error) {
			if len(parts) != 4 {
				return false, nil
			}
			id, err := strconv.ParseInt(parts[2], 10, 64)
			if err != nil {
				return false, nil
			}
			return true, h(ctx, extrawork.Callback{Actor: cb.From.ID, ChatID: cb.Message.Chat.ID, MessageID: cb.Message.ID, OrderID: id, ID: cb.ID, Verb: verb, Arg: parts[3]}, &s.extra)
		}
	}
}
func claimMessage(m *Message, actor int64) claims.Message {
	out := claims.Message{ChatID: m.Chat.ID, Actor: actor, ID: m.ID, Text: m.Text}
	if m.ReplyTo != nil {
		out.ReplyToMessageID = m.ReplyTo.ID
	}
	return out
}

type claimRouter struct{ f *featureRoutes }

func (a claimRouter) OnCommand(name string, h func(context.Context, claims.Message, string, claims.Session) error) {
	a.f.commands[name] = func(ctx context.Context, m *Message, args string, s *featureSession) error {
		return h(ctx, claimMessage(m, m.From.ID), args, s)
	}
}
func (a claimRouter) OnText(h func(context.Context, claims.Message, claims.Session) (bool, error)) {
	a.f.claimText = append(a.f.claimText, h)
}
func (a claimRouter) OnCallback(prefix string, h func(context.Context, claims.Callback, claims.Session) (bool, error)) {
	a.f.callbacks[prefix] = func(ctx context.Context, cb *Callback, _ []string, s *featureSession) (bool, error) {
		return h(ctx, claims.Callback{ID: cb.ID, Data: cb.Data, Actor: cb.From.ID, Message: claimMessage(cb.Message, cb.From.ID)}, s)
	}
}
func (f *featureRoutes) callback(ctx context.Context, cb *Callback) (bool, error) {
	parts := strings.Split(cb.Data, ":")
	key := parts[0]
	if key == "mk" && len(parts) > 1 {
		key += ":" + parts[1]
	}
	if h := f.callbacks[key]; h != nil {
		defer f.prune(cb.Message.Chat.ID)
		return h(ctx, cb, parts, f.session(cb.Message.Chat.ID))
	}
	return false, nil
}
