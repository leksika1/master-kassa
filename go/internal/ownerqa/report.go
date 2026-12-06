package ownerqa

import (
	"encoding/json"
	"fmt"
	"slices"
	"strings"
	"time"

	"github.com/shopspring/decimal"
)

const detailLimit = 20
const unpaidDays = 3

var moscow = time.FixedZone("MSK", 3*60*60)
var zero = decimal.New(0, -2)

// Period holds Moscow calendar dates. Their time-of-day and location are ignored.
type Period struct {
	Start time.Time
	End   time.Time
}

// Bounds returns the inclusive start and exclusive end as UTC instants.
func (p Period) Bounds() (time.Time, time.Time) {
	return dateIn(p.Start, moscow).UTC(), dateIn(p.End, moscow).UTC()
}

func (p Period) Label() string {
	const layout = "02.01.2006"
	last := dateIn(p.End, time.UTC).AddDate(0, 0, -1).Format(layout)
	start := p.Start.Format(layout)
	if start == last {
		return start
	}
	return start + " — " + last
}

func dateIn(t time.Time, loc *time.Location) time.Time {
	y, m, d := t.Date()
	return time.Date(y, m, d, 0, 0, 0, 0, loc)
}

func (p Period) contains(t time.Time) bool {
	start, end := p.Bounds()
	return !t.Before(start) && t.Before(end)
}

type report struct {
	data        map[string]any
	text        string
	metrics     map[string]string
	metricOrder []string
}

func money(value decimal.Decimal) string {
	// Python's format on Decimal uses round-half-even. Stored amounts are already exact kopecks.
	return strings.Replace(value.StringFixedBank(2), ".", ",", 1) + " ₽"
}

// rubles preserves the two places that Python's Decimal uses for database money and analytics.
func rubles(value decimal.Decimal) string { return value.StringFixed(2) }

func average(total decimal.Decimal, count int) decimal.Decimal {
	return total.DivRound(decimal.NewFromInt(int64(count)), 2)
}

func pythonSpace(r rune) bool {
	return r >= 0x1c && r <= 0x1f || strings.ContainsRune("\t\n\v\f\r \x85\xa0\u1680\u2028\u2029\u202f\u205f\u3000", r) ||
		r >= 0x2000 && r <= 0x200a
}

func label(value string) string {
	chars := []rune(strings.Join(strings.FieldsFunc(value, pythonSpace), " "))
	return string(chars[:min(len(chars), 250)])
}

func details(title string, rows []string) string {
	lines := append([]string{title}, firstDetails(rows)...)
	if len(rows) > detailLimit {
		lines = append(lines, fmt.Sprintf("Ещё записей: %d. Уточните период или фильтр.", len(rows)-detailLimit))
	}
	return strings.Join(lines, "\n")
}

func firstDetails[T any](rows []T) []T {
	if rows == nil {
		return []T{}
	}
	return rows[:min(len(rows), detailLimit)]
}

func textValue(value any) string {
	s, _ := value.(string)
	return s
}

func sortedKeys[V any](rows map[string]V) []string {
	keys := make([]string, 0, len(rows))
	for key := range rows {
		keys = append(keys, key)
	}
	slices.Sort(keys)
	return keys
}

func integer(value any) (int64, bool) {
	switch value := value.(type) {
	case int:
		return int64(value), true
	case int64:
		return value, true
	case json.Number:
		n, err := value.Int64()
		return n, err == nil
	default:
		return 0, false
	}
}
