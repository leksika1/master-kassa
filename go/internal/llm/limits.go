package llm

import (
	"context"
	"sync"
	"time"
)

type RateLimitError string

func (e RateLimitError) Error() string { return string(e) }

type requestEvent struct {
	actor int64
	at    time.Time
}

// RequestLimits belongs to one business and is shared by text, voice and tools.
type RequestLimits struct {
	mu      sync.Mutex
	recent  []requestEvent
	running int
}
type admissionKey struct{}
type admission struct {
	limits   *RequestLimits
	actor    int64
	once     sync.Once
	err      error
	admitted bool
}

func (l *RequestLimits) Update(ctx context.Context, actor int64) (context.Context, func()) {
	a := &admission{limits: l, actor: actor}
	return context.WithValue(ctx, admissionKey{}, a), func() {
		if a.admitted {
			l.mu.Lock()
			l.running--
			l.mu.Unlock()
		}
	}
}

// Admit counts an update once even if it transcribes voice and makes several tool turns.
func Admit(ctx context.Context) error {
	a, _ := ctx.Value(admissionKey{}).(*admission)
	if a == nil {
		return nil
	}
	a.once.Do(func() { a.err = a.limits.admit(a.actor); a.admitted = a.err == nil })
	return a.err
}

func (l *RequestLimits) admit(actor int64) error {
	l.mu.Lock()
	defer l.mu.Unlock()
	now := time.Now()
	start := 0
	for start < len(l.recent) && now.Sub(l.recent[start].at) >= time.Minute {
		start++
	}
	l.recent = l.recent[start:]
	count := 0
	for _, event := range l.recent {
		if event.actor == actor {
			count++
		}
	}
	if count >= 6 || len(l.recent) >= 60 {
		return RateLimitError("Запросы приходят слишком часто. Попробуйте через минуту.")
	}
	if l.running >= 4 {
		return RateLimitError("Сейчас обрабатывается слишком много запросов. Попробуйте чуть позже.")
	}
	l.recent = append(l.recent, requestEvent{actor, now})
	l.running++
	return nil
}
