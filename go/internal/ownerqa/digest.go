package ownerqa

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"
)

const (
	DigestSent          = "owner_digest"
	DigestAttempt       = "owner_digest_attempt"
	DigestRejectedEvent = "owner_digest_rejected"
	DigestUnknown       = "owner_digest_unknown"
)

// DigestRejected means Telegram confirmed the message was not sent.
type DigestRejected struct{ RetryAfter time.Duration }

func (*DigestRejected) Error() string { return "Telegram rejected owner digest" }

func digestMoney(data map[string]any) string {
	return strings.Replace(textValue(data["total_rub"]), ".", ",", 1) + " ₽"
}

func (a analytics) dailyDigest(ctx context.Context, at time.Time) (string, error) {
	today := dateIn(at.In(moscow), moscow)
	p := Period{Start: today.AddDate(0, 0, -1), End: today}
	orders, err := a.workOrders(ctx, p, "")
	if err != nil {
		return "", err
	}
	revenue, err := a.revenue(ctx, p, "", "", "")
	if err != nil {
		return "", err
	}
	refunds, err := a.refundsByReason(ctx, p)
	if err != nil {
		return "", err
	}
	declined, err := a.extraWork(ctx, p, "declined")
	if err != nil {
		return "", err
	}
	reminders, err := a.unpaidReminders(ctx, p)
	if err != nil {
		return "", err
	}
	unpaid, err := a.unpaid(ctx, unpaidDays, at)
	if err != nil {
		return "", err
	}
	lines := []string{
		"Сводка за " + p.Label(),
		fmt.Sprintf("Новых заказов: %d.", orders.data["count"]),
	}
	for _, key := range []string{"provider_total_and_count", "reconciliation_total_and_count"} {
		if metric, exists := revenue.metrics[key]; exists {
			lines = append(lines, metric)
		}
	}
	lines = append(lines,
		fmt.Sprintf("Возвратов: %d на %s.", refunds.data["count"], digestMoney(refunds.data)),
		fmt.Sprintf("Отклонённых позиций допработ: %d.", declined.data["count"]),
		fmt.Sprintf("Поставлено в очередь напоминаний клиентам: %d.", reminders.data["client_reminders"]),
		fmt.Sprintf("Сейчас не оплачены дольше %d дн.: %d на %s.", unpaidDays, unpaid.data["count"], digestMoney(unpaid.data)),
	)
	return strings.Join(lines, "\n"), nil
}

var digestTimePattern = regexp.MustCompile(`^[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:[.,][0-9]+)?)?$`)

// ParseDigestTime mirrors OWNER_DIGEST_TIME validation and its default of 09:00 Moscow time.
func ParseDigestTime(value string) (time.Duration, error) {
	if value == "" {
		return 9 * time.Hour, nil
	}
	if digestTimePattern.MatchString(value) {
		if t, err := time.Parse("15:04:05", value); err == nil {
			return timeOfDay(t.Truncate(time.Microsecond)), nil
		}
		if t, err := time.Parse("15:04", value); err == nil {
			return timeOfDay(t), nil
		}
	}
	return 0, errors.New("use local Moscow time without a timezone")
}

func timeOfDay(t time.Time) time.Duration {
	return time.Duration(t.Hour())*time.Hour + time.Duration(t.Minute())*time.Minute +
		time.Duration(t.Second())*time.Second + time.Duration(t.Nanosecond())
}

// DigestDue tests the latest delivery event for a date and recipient. A zero event is due.
func DigestDue(event AuditEvent, at time.Time) (bool, error) {
	if event.Tool == "" {
		return true, nil
	}
	if event.Tool != DigestRejectedEvent {
		return false, nil
	}
	retry := event.Reason[strings.LastIndexByte(event.Reason, ':')+1:]
	next, err := strconv.ParseInt(retry, 10, 64)
	return err == nil && at.Unix() >= next, err
}

type DigestSchedule struct {
	qa     *Service
	sendAt time.Duration
}

func NewDigestSchedule(qa *Service, sendAt time.Duration) *DigestSchedule {
	return &DigestSchedule{qa: qa, sendAt: sendAt}
}

func (s *DigestSchedule) key(ownerID int64, day string) string {
	return fmt.Sprintf("%d:%d:%s", s.qa.analytics.businessID, ownerID, day)
}

// Tick mirrors DigestSchedule.tick and takes the instant once per iteration.
func (s *DigestSchedule) Tick(ctx context.Context, at time.Time) error {
	local := at.In(moscow)
	if timeOfDay(local) < s.sendAt {
		return nil
	}
	a := s.qa.analytics
	owners, err := a.store.Owners(ctx, a.businessID)
	if err != nil {
		return err
	}
	owners = slices.Clone(owners)
	slices.Sort(owners)
	day := local.Format(time.DateOnly)
	var due []int64
	for _, ownerID := range slices.Compact(owners) {
		event, err := a.store.LatestDigest(ctx, s.key(ownerID, day))
		if err != nil {
			return err
		}
		ready, err := DigestDue(event, at)
		if err != nil {
			return err
		}
		if ready {
			due = append(due, ownerID)
		}
	}
	if len(due) == 0 {
		return nil
	}
	text, err := a.dailyDigest(ctx, at)
	if err != nil {
		return err
	}
	for _, ownerID := range due {
		err := s.send(ctx, ownerID, s.key(ownerID, day), text, at)
		if ctx.Err() != nil {
			return ctx.Err()
		}
		if err != nil {
			slog.Warn("owner_digest_delivery_failed", "type", fmt.Sprintf("%T", err))
		}
	}
	return nil
}

func (s *DigestSchedule) send(ctx context.Context, ownerID int64, key, text string, at time.Time) error {
	a := s.qa.analytics
	reserved, err := a.store.ReserveDigest(ctx, a.businessID, ownerID, key, at)
	if err != nil || !reserved {
		return err
	}
	start := time.Now()
	err = s.qa.messenger.SendMessage(ctx, ownerID, text)
	if ctx.Err() != nil {
		// A stopped worker leaves its durable attempt for reconciliation.
		return ctx.Err()
	}
	event := AuditEvent{Tool: DigestSent, Allowed: true, Reason: key}
	if err != nil {
		var rejected *DigestRejected
		if errors.As(err, &rejected) {
			retryAt := at.Add(time.Since(start)).Add(max(time.Minute, rejected.RetryAfter))
			unix := retryAt.Unix()
			if retryAt.Nanosecond() != 0 {
				unix++
			}
			event = AuditEvent{Tool: DigestRejectedEvent, Reason: fmt.Sprintf("%s:%d", key, unix)}
		} else {
			slog.Warn("owner_digest_outcome_unknown", "type", fmt.Sprintf("%T", err))
			event = AuditEvent{Tool: DigestUnknown, Reason: key}
		}
	}
	return a.store.Audit(ctx, event)
}

// RegisterPoller installs payment observations and, when enabled, the independent daily digest tick.
// The core poller continues to own the reminder and overdue notification queue.
func RegisterPoller(poller Poller, qa *Service, digestEnabled bool, sendAt time.Duration) {
	poller.RegisterPaymentObservation(ObservePayment)
	if digestEnabled {
		schedule := NewDigestSchedule(qa, sendAt)
		poller.RegisterPeriodic(DigestSent, time.Minute, func(ctx context.Context) error {
			return schedule.Tick(ctx, qa.clock.Now())
		})
	}
}
