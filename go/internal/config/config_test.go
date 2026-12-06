package config

import (
	"strings"
	"testing"
	"time"
)

func TestReminderIntervalRejectsOverflowAndSubMicrosecondRounding(t *testing.T) {
	for _, raw := range []string{"inf", "1e100", "1e6", "0.00000000001", "NaN", "0"} {
		if _, err := reminderInterval(raw); err == nil || !strings.Contains(err.Error(), "REMINDER_HOURS") {
			t.Errorf("accepted invalid interval %q: %v", raw, err)
		}
	}
	if got, err := reminderInterval("0.5"); got != 30*time.Minute || err != nil {
		t.Fatalf("fractional reminder interval = %v, %v", got, err)
	}
}
