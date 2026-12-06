package bot

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"strconv"
	"strings"
	"time"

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
	BotName      string
	Orders       *services.Orders
	Billing      *services.Billing
	Poller       *worker.Poller
	Speech       stt.Transcriber
	Fake         *mcp.Fake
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

const updateDrainTimeout = 15 * time.Second

func (r *Runtime) Run(stopping context.Context) {
	r.RunWithShutdown(context.WithoutCancel(stopping), stopping)
}

// RunWithShutdown drains the current update on a graceful stop. Cancellation
// of ctx (for example after a lost database lock) aborts all processing.
func (r *Runtime) RunWithShutdown(ctx, stopping context.Context) {
	r.state = make(map[int64]*dialog)
	polling, cancelPoll := context.WithCancel(ctx)
	defer cancelPoll()
	unlink := context.AfterFunc(stopping, cancelPoll)
	defer unlink()
	var offset, confirmed int64
	backoff := time.Second
	for polling.Err() == nil && stopping.Err() == nil {
		updates, err := r.API.updates(polling, offset)
		if err != nil {
			if !waitTelegramRetry(polling, backoff, err) {
				break
			}
			backoff = min(2*backoff, 5*time.Second)
			continue
		}
		confirmed = offset
		backoff = time.Second
		for _, update := range updates {
			if polling.Err() != nil || stopping.Err() != nil {
				break
			}
			if !r.drainableUpdate(ctx, stopping, update) {
				break
			}
			offset = max(offset, update.ID+1)
		}
	}
	if ctx.Err() == nil && offset != confirmed {
		ack, cancel := context.WithTimeout(ctx, 5*time.Second)
		defer cancel()
		if err := r.API.acknowledge(ack, offset); err != nil {
			slog.Warn("telegram_shutdown_ack_failed", "type", fmt.Sprintf("%T", err))
		}
	}
}

func (r *Runtime) drainableUpdate(ctx, stopping context.Context, update Update) bool {
	handling, cancel := context.WithCancel(ctx)
	defer cancel()
	stopDrain := context.AfterFunc(stopping, func() {
		timer := time.NewTimer(updateDrainTimeout)
		defer timer.Stop()
		select {
		case <-handling.Done():
		case <-timer.C:
			cancel()
		}
	})
	defer stopDrain()
	r.handle(handling, update)
	return handling.Err() == nil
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
					delete(r.state, cb.Message.Chat.ID)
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
	state := r.state[m.Chat.ID]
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
				delete(r.state, m.Chat.ID)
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
		if binding, found := r.limitPrompts[m.Chat.ID][m.ReplyTo.ID]; found {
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
