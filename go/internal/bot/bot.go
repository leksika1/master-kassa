package bot

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"strconv"
	"strings"
	"sync"

	"github.com/leksika1/master-kassa/go/internal/claims"
	"github.com/leksika1/master-kassa/go/internal/extrawork"
	"github.com/leksika1/master-kassa/go/internal/llm"
	"github.com/leksika1/master-kassa/go/internal/mcp"
	"github.com/leksika1/master-kassa/go/internal/rules"
	"github.com/leksika1/master-kassa/go/internal/services"
	"github.com/leksika1/master-kassa/go/internal/stt"
	"github.com/leksika1/master-kassa/go/internal/worker"
)

type Runtime struct {
	API          *API
	Updates      UpdateJournal
	BotID        int64
	BotName      string
	Orders       *services.Orders
	Billing      *services.Billing
	Poller       *worker.Poller
	Speech       stt.Transcriber
	Fake         *mcp.Fake
	stateMu      sync.Mutex
	state        map[int64]*dialog
	limitPrompts map[int64]map[int64]limitPrompt
	features     *featureRoutes
	limits       llm.RequestLimits
}
type dialog struct {
	kind, name, contact string
	order, revision     int
}
type limitPrompt struct{ order, version int }

func (r *Runtime) dialogFor(chat int64) *dialog {
	r.stateMu.Lock()
	defer r.stateMu.Unlock()
	return r.state[chat]
}
func (r *Runtime) setDialog(chat int64, state *dialog) {
	r.stateMu.Lock()
	defer r.stateMu.Unlock()
	if state == nil {
		delete(r.state, chat)
		return
	}
	if r.state == nil {
		r.state = make(map[int64]*dialog)
	}
	r.state[chat] = state
}

func (r *Runtime) handle(ctx context.Context, update Update) {
	if cb := update.Callback; cb != nil {
		if cb.Message == nil || cb.Message.Chat.Type != "private" || cb.From.ID <= 0 {
			return
		}
		ctx, release := r.limits.Update(ctx, cb.From.ID)
		defer release()
		if r.features != nil {
			handled, err := r.features.callback(ctx, cb)
			if err != nil {
				r.sendError(ctx, cb.Message.Chat.ID, err)
			}
			if handled || err != nil {
				if err == nil && cb.Data != "" && r.features.session(cb.Message.Chat.ID).State() != "" {
					r.setDialog(cb.Message.Chat.ID, nil)
				}
				if err != nil {
					_ = r.API.answer(ctx, cb.ID)
				}
				r.features.prune(cb.Message.Chat.ID)
				return
			}
		}
		parts := strings.Split(cb.Data, ":")
		if len(parts) != 4 || parts[0] != "mk" {
			return
		}
		id, err := strconv.Atoi(parts[2])
		if err != nil {
			return
		}
		handled, err := r.callback(ctx, cb, parts[1], id, parts[3])
		if err != nil {
			r.sendError(ctx, cb.Message.Chat.ID, err)
		}
		if handled {
			_ = r.API.answer(ctx, cb.ID)
		}
		return
	}
	m := update.Message
	if m == nil || m.Chat.Type != "private" || m.From == nil || m.From.ID <= 0 {
		return
	}
	ctx, release := r.limits.Update(ctx, m.From.ID)
	defer release()
	if err := r.message(ctx, m); err != nil {
		r.sendError(ctx, m.Chat.ID, err)
	}
}

func (r *Runtime) sendError(ctx context.Context, chat int64, err error) {
	if ctx.Err() != nil {
		return
	}
	text := "Действие не выполнено. Попробуйте ещё раз или обратитесь к мастеру."
	var violation rules.Violation
	var flow services.FlowError
	var extraFlow extrawork.FlowError
	var extraGuard *extrawork.GuardViolation
	var claimFlow claims.FlowError
	var claimGuard *claims.GuardViolation
	var rateLimit llm.RateLimitError
	if errors.As(err, &violation) || errors.As(err, &flow) || errors.As(err, &extraFlow) || errors.As(err, &extraGuard) || errors.As(err, &claimFlow) || errors.As(err, &claimGuard) || errors.As(err, &rateLimit) {
		text = err.Error()
	} else {
		slog.Error("bot_update_failed", "type", fmt.Sprintf("%T", err))
	}
	_, _ = r.API.Send(ctx, chat, text, nil)
}

func (r *Runtime) say(ctx context.Context, chat int64, text string, markup any) error {
	_, err := r.API.Send(ctx, chat, text, markup)
	return err
}
func (r *Runtime) long(ctx context.Context, chat int64, text string, markup any) error {
	const limit = 3700
	parts := []string{}
	current := ""
	for _, line := range strings.Split(text, "\n") {
		chars := []rune(line)
		for len(chars) > limit {
			if current != "" {
				parts = append(parts, current)
				current = ""
			}
			parts = append(parts, string(chars[:limit]))
			chars = chars[limit:]
		}
		if len([]rune(current))+len(chars)+1 > limit && current != "" {
			parts = append(parts, current)
			current = ""
		}
		if current != "" {
			current += "\n"
		}
		current += string(chars)
	}
	if current != "" {
		parts = append(parts, current)
	}
	for i, part := range parts {
		var controls any
		if i == len(parts)-1 {
			controls = markup
		}
		if err := r.say(ctx, chat, part, controls); err != nil {
			return err
		}
	}
	return nil
}

func (r *Runtime) message(ctx context.Context, m *Message) error {
	state := r.dialogFor(m.Chat.ID)
	if strings.HasPrefix(m.Text, "/") {
		name, args, _ := strings.Cut(m.Text, " ")
		name, target, _ := strings.Cut(name, "@")
		if target != "" && !strings.EqualFold(target, r.BotName) {
			return nil
		}
		args = strings.TrimSpace(args)
		name = strings.ToLower(name)
		switch name {
		case "/start":
			return r.start(ctx, m, args)
		case "/help":
			return r.help(ctx, m)
		case "/new":
			return r.newOrder(ctx, m)
		case "/orders":
			return r.activeOrders(ctx, m)
		case "/owner", "/reconcile":
			return r.owner(ctx, m, name, args)
		}
		if r.features != nil {
			command := strings.TrimPrefix(name, "/")
			if h := r.features.commands[command]; h != nil {
				r.setDialog(m.Chat.ID, nil)
				defer r.features.prune(m.Chat.ID)
				return h(ctx, m, args, r.features.session(m.Chat.ID))
			}
			if command == "ask" || command == "digest" || command == "unpaid" {
				copy := *m
				copy.Text = args
				return r.features.ownerMessage(ctx, &copy, command, state != nil)
			}
		}
		return nil
	}
	if m.ReplyTo != nil && m.Text != "" {
		if binding, found := r.limitPromptFor(m.Chat.ID, m.ReplyTo.ID); found {
			return r.customLimit(ctx, m, binding)
		}
	}
	if state == nil {
		if r.features != nil {
			return r.features.text(ctx, m)
		}
		return nil
	}
	switch state.kind {
	case "name", "contact", "asset":
		if m.Text != "" {
			return r.intake(ctx, m, state)
		}
	case "transcript":
		if m.Voice != nil || m.Text != "" {
			return r.transcript(ctx, m, state)
		}
	case "manual":
		if m.Text != "" {
			return r.manual(ctx, m, state)
		}
	}
	return nil
}

func callbackAction(cb *Callback, text string) rules.HumanAction {
	return rules.HumanAction{Actor: cb.From.ID, MessageID: cb.Message.ID, Event: "cb:" + cb.ID, Text: text}
}
func (r *Runtime) callback(ctx context.Context, cb *Callback, verb string, order int, arg string) (bool, error) {
	switch verb {
	case "join", "lim", "limitok", "card", "invoice", "retrylink", "retrycard", "retryinv", "fake":
		return true, r.clientAction(ctx, cb, verb, order, arg)
	case "open", "diag", "draft", "edit", "confirm", "begin", "done", "close":
		return true, r.masterAction(ctx, cb, verb, order, arg)
	default:
		return false, nil
	}
}
