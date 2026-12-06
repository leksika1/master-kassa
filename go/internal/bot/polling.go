package bot

import (
	"context"
	"fmt"
	"log/slog"
	"time"
)

const (
	activeChats         = 8
	pendingPollInterval = 200 * time.Millisecond
	updateDrainTimeout  = 15 * time.Second
)

// UpdateJournal is scoped to a single Telegram bot.
type UpdateJournal interface {
	Receive(context.Context, int64, []int64) ([]int64, error)
	Record(context.Context, int64) error
}

type updateEntry struct {
	update  Update
	chat    int64
	handled bool
}
type updateResult struct {
	entry   *updateEntry
	handled bool
	err     error
}
type pendingUpdates struct {
	queue   []*updateEntry
	queued  map[int64]*updateEntry
	active  map[int64]bool
	results chan updateResult
}

func newPendingUpdates() *pendingUpdates {
	return &pendingUpdates{queued: make(map[int64]*updateEntry), active: make(map[int64]bool), results: make(chan updateResult, activeChats)}
}
func chatID(update Update) int64 {
	if m := update.Message; m != nil {
		return m.Chat.ID
	}
	if cb := update.Callback; cb != nil {
		if cb.Message != nil {
			return cb.Message.Chat.ID
		}
		return cb.From.ID
	}
	return 0
}
func (p *pendingUpdates) receive(ctx context.Context, journal UpdateJournal, updates []Update, offset, acknowledged int64) error {
	ids := make([]int64, 0, len(updates))
	for _, update := range updates {
		if update.ID < offset || p.queued[update.ID] != nil {
			continue
		}
		entry := &updateEntry{update: update, chat: chatID(update)}
		p.queued[update.ID] = entry
		p.queue = append(p.queue, entry)
		ids = append(ids, update.ID)
	}
	if journal != nil {
		handled, err := journal.Receive(ctx, acknowledged, ids)
		if err != nil {
			return err
		}
		for _, id := range handled {
			p.queued[id].handled = true
		}
	}
	return nil
}
func (p *pendingUpdates) start(ctx, stopping context.Context, r *Runtime) {
	for _, entry := range p.queue {
		if len(p.active) >= activeChats || ctx.Err() != nil || stopping.Err() != nil {
			return
		}
		if entry.handled || p.active[entry.chat] {
			continue
		}
		p.active[entry.chat] = true
		go func() {
			result := updateResult{entry: entry, handled: r.drainableUpdate(ctx, stopping, entry.update)}
			if result.handled && r.Updates != nil {
				record, cancel := context.WithTimeout(ctx, 5*time.Second)
				result.err = r.Updates.Record(record, entry.update.ID)
				cancel()
			}
			p.results <- result
		}()
	}
}
func (p *pendingUpdates) complete(result updateResult) error {
	delete(p.active, result.entry.chat)
	result.entry.handled = result.handled && result.err == nil
	return result.err
}
func (p *pendingUpdates) advance(offset int64) int64 {
	// IDs need not be consecutive; the prefix is defined by Telegram's delivery order.
	for len(p.queue) > 0 && p.queue[0].handled {
		id := p.queue[0].update.ID
		delete(p.queued, id)
		p.queue[0] = nil
		p.queue = p.queue[1:]
		offset = max(offset, id+1)
	}
	return offset
}

func (r *Runtime) Run(stopping context.Context) error {
	return r.RunWithShutdown(context.WithoutCancel(stopping), stopping)
}

// RunWithShutdown drains active chats on a graceful stop. Cancellation of ctx
// aborts handlers, for example when the runtime database lock is lost.
func (r *Runtime) RunWithShutdown(ctx, stopping context.Context) error {
	ctx, abort := context.WithCancel(ctx)
	pending := newPendingUpdates()
	defer func() {
		abort()
		for len(pending.active) > 0 {
			_ = pending.complete(<-pending.results)
		}
	}()
	polling, cancelPoll := context.WithCancel(ctx)
	defer cancelPoll()
	unlink := context.AfterFunc(stopping, cancelPoll)
	defer unlink()
	var offset, confirmed int64
	backoff := time.Second
	for polling.Err() == nil && stopping.Err() == nil {
		for len(pending.results) > 0 {
			if err := pending.complete(<-pending.results); err != nil {
				return err
			}
		}
		offset = pending.advance(offset)
		pending.start(ctx, stopping, r)
		if len(pending.active) > 0 && offset == confirmed {
			timer := time.NewTimer(pendingPollInterval)
			select {
			case result := <-pending.results:
				timer.Stop()
				if err := pending.complete(result); err != nil {
					return err
				}
				continue
			case <-polling.Done():
				timer.Stop()
				continue
			case <-timer.C:
			}
		}
		timeout := 10
		if len(pending.queue) > 0 {
			timeout = 0
		}
		updates, err := r.API.updates(polling, offset, timeout)
		if err != nil {
			if !waitTelegramRetry(polling, backoff, err) {
				break
			}
			backoff = min(2*backoff, 5*time.Second)
			continue
		}
		backoff = time.Second
		acknowledged := int64(0)
		if offset != confirmed {
			acknowledged = offset
		}
		confirmed = offset
		if err = pending.receive(ctx, r.Updates, updates, offset, acknowledged); err != nil {
			return err
		}
	}

	var journalErr error
	for len(pending.active) > 0 {
		if err := pending.complete(<-pending.results); err != nil && journalErr == nil {
			journalErr = err
		}
	}
	offset = pending.advance(offset)
	if ctx.Err() == nil && offset != confirmed {
		ack, cancel := context.WithTimeout(ctx, 5*time.Second)
		defer cancel()
		if err := r.API.acknowledge(ack, offset); err != nil {
			slog.Warn("telegram_shutdown_ack_failed", "type", fmt.Sprintf("%T", err))
		} else if r.Updates != nil {
			if _, err = r.Updates.Receive(ack, offset, nil); err != nil && journalErr == nil {
				journalErr = err
			}
		}
	}
	return journalErr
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
