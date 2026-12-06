package llm

import (
	"strings"
	"testing"
)

func TestPhoneMaskingPreservesValidatedCalendarRanges(t *testing.T) {
	const phone = "+7 (999) 123-45-67"
	for _, period := range []string{"2026-11-25 по 2026-12-05", "2026-11-25 — 2026-12-05", "2026-11-25-2026-12-05", "25.11.2026–05.12.2026"} {
		t.Run(period, func(t *testing.T) {
			for _, question := range []string{"Выручка " + period + "? Телефон " + phone, "Выручка " + phone + " " + period + "?"} {
				got := Mask(question)
				if !strings.Contains(got, period) || strings.Contains(got, phone) || !strings.Contains(got, "[redacted]") {
					t.Fatal(got)
				}
			}
		})
	}
	if got := Mask("2026-02-30 — 2026-11-31"); !strings.Contains(got, "[redacted]") {
		t.Fatal("invalid dates were exempted", got)
	}
}
