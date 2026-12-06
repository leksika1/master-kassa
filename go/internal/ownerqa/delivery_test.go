package ownerqa

import (
	"context"
	"errors"
	"fmt"
	"reflect"
	"slices"
	"strings"
	"testing"
	"time"
)

type sendFunc func(context.Context, int64, string) error

func (f sendFunc) SendMessage(ctx context.Context, id int64, text string) error {
	return f(ctx, id, text)
}

type transcribeFunc func(context.Context, string) (string, error)

func (f transcribeFunc) TranscribeVoice(ctx context.Context, id string) (string, error) {
	return f(ctx, id)
}

type registeredRouter struct{ handler MessageHandler }

func (r *registeredRouter) RegisterOwnerQA(handler MessageHandler) { r.handler = handler }

type registeredPoller struct {
	observer PaymentObserver
	name     string
	interval time.Duration
	tick     func(context.Context) error
}

func (r *registeredPoller) RegisterPaymentObservation(observer PaymentObserver) {
	r.observer = observer
}
func (r *registeredPoller) RegisterPeriodic(name string, interval time.Duration, tick func(context.Context) error) {
	r.name, r.interval, r.tick = name, interval, tick
}

func TestBotRoutesOwnersTextVoiceAndCommands(t *testing.T) {
	var replies, downloaded []string
	var chats []int64
	messenger := sendFunc(func(_ context.Context, id int64, text string) error {
		replies, chats = append(replies, text), append(chats, id)
		return nil
	})
	stt := transcribeFunc(func(_ context.Context, file string) (string, error) {
		downloaded = append(downloaded, file)
		return "Кто не оплатил?", nil
	})
	turn := call("unpaid", `{"older_than_days":3}`)
	end := say(`{"metrics":["m1.debtors_and_link_statuses"]}`)
	chat := &scriptLLM{turns: []Turn{turn, end, turn, end}}
	qa := service(seedStore(), nil, chat, messenger, stt)
	router := &registeredRouter{}
	Register(router, qa)
	update := Message{ActorID: 555, ChatID: 999, Text: ptr("Кто не оплатил?")}
	handle := func(want bool) {
		t.Helper()
		handled, err := router.handler(t.Context(), update)
		check(t, err)
		if handled != want {
			t.Fatalf("handled=%v for %+v", handled, update)
		}
	}
	handle(false)
	update.Command = "digest"
	handle(true)
	if replies[0] != ownerOnly || len(chat.history) != 0 {
		t.Fatal(replies)
	}
	update.ActorID = ownerID
	handle(true)
	includes(t, replies[1], "Сводка за 04.12.2026")
	update.Command = "unpaid"
	handle(true)
	includes(t, replies[2], "Борис")
	update.Command, update.HasState = "", true
	handle(false)
	update.HasState, update.Text = false, ptr("/other")
	handle(false)
	update.Text = ptr("Кто не оплатил?")
	handle(true)
	includes(t, replies[3], "Борис · 6500,00 ₽")
	update.Text = nil
	update.Voice = &Voice{FileID: "file", Duration: 3 * time.Second}
	handle(true)
	includes(t, replies[4], "Борис · 6500,00 ₽")
	update.Voice.Duration = 241 * time.Second
	handle(true)
	update.Voice.Duration, update.Voice.FileSize = time.Second, 19_000_001
	handle(true)
	if !slices.Equal(downloaded, []string{"file"}) || replies[5] != voiceTooLong || replies[6] != voiceTooLong {
		t.Fatalf("replies=%v downloaded=%v", replies, downloaded)
	}
	for _, chat := range chats {
		if chat != 999 {
			t.Fatal(chats)
		}
	}
}

func TestLongReplySplitsUnicodeAndPreservesLines(t *testing.T) {
	long := strings.Repeat("я", 3701)
	got := messageParts("один\r\n" + long + "\nдва")
	want := []string{"один", strings.Repeat("я", 3700), "я\nдва"}
	if !slices.Equal(got, want) {
		t.Fatalf("got %d parts", len(got))
	}
}

func TestDigestScheduleRetriesConfirmedRejectionsOnly(t *testing.T) {
	store := seedStore()
	store.owners = []int64{102, 101, 102}
	var receipts []int64
	reject := true
	messenger := sendFunc(func(ctx context.Context, id int64, text string) error {
		event, err := store.LatestDigest(ctx, fmt.Sprintf("7:%d:2026-12-05", id))
		check(t, err)
		if event.Tool != DigestAttempt {
			t.Fatal(event)
		}
		includes(t, text, "Сводка за 04.12.2026")
		includes(t, text, "подтверждённые при сверке за период 04.12.2026: 3800,00 ₽. Число оплат: 2.")
		includes(t, text, "Возвратов: 1 на 300,00 ₽.")
		if id == 102 && reject {
			reject = false
			return &DigestRejected{RetryAfter: 2 * time.Minute}
		}
		receipts = append(receipts, id)
		return nil
	})
	qa := service(store, nil, nil, messenger, nil)
	s := NewDigestSchedule(qa, 9*time.Hour)
	start := at.Truncate(24 * time.Hour).Add(6 * time.Hour)
	check(t, s.Tick(t.Context(), start.Add(-time.Minute)))
	if len(receipts) != 0 || len(store.audit) != 0 {
		t.Fatal("sent too early")
	}
	check(t, s.Tick(t.Context(), start))
	s = NewDigestSchedule(qa, 9*time.Hour)
	check(t, s.Tick(t.Context(), start.Add(time.Minute)))
	if !slices.Equal(receipts, []int64{101}) {
		t.Fatal(receipts)
	}
	check(t, s.Tick(t.Context(), start.Add(3*time.Minute)))
	check(t, s.Tick(t.Context(), at))
	if !slices.Equal(receipts, []int64{101, 102}) {
		t.Fatal(receipts)
	}
	var events []string
	for _, row := range store.audit {
		events = append(events, row.Tool)
	}
	if !slices.Equal(events, []string{DigestAttempt, DigestSent, DigestAttempt, DigestRejectedEvent, DigestAttempt, DigestSent}) {
		t.Fatal(store.audit)
	}
}

func TestDigestUnknownAndInterruptedAreNotRetried(t *testing.T) {
	for _, interrupted := range []bool{false, true} {
		store := seedStore()
		sent := 0
		ctx, cancel := context.WithCancel(t.Context())
		messenger := sendFunc(func(context.Context, int64, string) error {
			sent++
			if interrupted {
				cancel()
				return context.Canceled
			}
			return errors.New("timeout with unknown outcome")
		})
		qa := service(store, nil, nil, messenger, nil)
		s := NewDigestSchedule(qa, 9*time.Hour)
		err := s.Tick(ctx, at)
		cancel()
		want := []AuditEvent{{Tool: DigestAttempt, Allowed: true, Reason: "7:101:2026-12-05"}}
		if !interrupted {
			check(t, err)
			want = append(want, AuditEvent{Tool: DigestUnknown, Reason: "7:101:2026-12-05"})
		} else if !errors.Is(err, context.Canceled) {
			t.Fatal(err)
		}
		check(t, NewDigestSchedule(qa, 9*time.Hour).Tick(t.Context(), at.Add(5*time.Minute)))
		if sent != 1 || !reflect.DeepEqual(store.audit, want) {
			t.Fatalf("sent=%d audit=%+v", sent, store.audit)
		}
	}
}

func TestConcurrentDigestSchedulesNeverResendInFlight(t *testing.T) {
	store := seedStore()
	sending, release := make(chan struct{}), make(chan struct{})
	defer close(release)
	messenger := sendFunc(func(ctx context.Context, _ int64, _ string) error {
		select {
		case <-sending:
			return errors.New("duplicate send")
		default:
			close(sending)
		}
		select {
		case <-release:
			return nil
		case <-ctx.Done():
			return ctx.Err()
		}
	})
	qa := service(store, nil, nil, messenger, nil)
	ctx, cancel := context.WithTimeout(t.Context(), 3*time.Second)
	defer cancel()
	first := make(chan error, 1)
	go func() { first <- NewDigestSchedule(qa, 9*time.Hour).Tick(ctx, at) }()
	select {
	case <-sending:
	case <-ctx.Done():
		t.Fatal(ctx.Err())
	}
	check(t, NewDigestSchedule(qa, 9*time.Hour).Tick(ctx, at))
	before, err := store.LatestDigest(ctx, "7:101:2026-12-05")
	check(t, err)
	if before.Tool != DigestAttempt {
		t.Fatal(before)
	}
	cancel()
	if err := <-first; !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
}

func TestPollerRegistrationAndLocalTime(t *testing.T) {
	clockTime, err := ParseDigestTime("")
	check(t, err)
	if clockTime != 9*time.Hour {
		t.Fatal(clockTime)
	}
	if _, err := ParseDigestTime("09:00+03:00"); err == nil {
		t.Fatal("offset accepted")
	}
	qa := service(seedStore(), nil, nil, sendFunc(func(context.Context, int64, string) error { return nil }), nil)
	probe := &registeredPoller{}
	RegisterPoller(probe, qa, false, clockTime)
	if probe.observer == nil || probe.tick != nil {
		t.Fatal("wrong disabled hooks")
	}
	RegisterPoller(probe, qa, true, clockTime)
	if probe.tick == nil || probe.interval != time.Minute || probe.name != "owner_digest" {
		t.Fatal("missing periodic digest")
	}
	check(t, probe.tick(t.Context()))

	var observation PaymentObservation
	probe.observer(&observation, "pending", false, nil,
		map[string]any{"confirmation": map[string]any{"expires_at": "2026-12-05T18:00:00+03:00"}})
	if observation.Result["checkout_expires_at"] != "2026-12-05T15:00:00+00:00" {
		t.Fatal(observation)
	}
}
