package ownerqa

import (
	"errors"
	"regexp"
	"strconv"
	"strings"
	"time"
)

var (
	scopeDate  = regexp.MustCompile(`\b(?:\d{4}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}\.\d{4})\b`)
	monthNames = []string{`январ[ьяе]`, `феврал[ьяе]`, `март[ае]?`, `апрел[ьяе]`, `ма[йяе]`,
		`июн[ьяе]`, `июл[ьяе]`, `август[ае]?`, `сентябр[ьяе]`, `октябр[ьяе]`, `ноябр[ьяе]`, `декабр[ьяе]`}
	scopeMonth    = regexp.MustCompile(`(?:^|[^\pL\pN])(` + strings.Join(monthNames, "|") + `)(?:\s+(\d{4}))?(?:$|[^\pL\pN])`)
	scopeDays     = regexp.MustCompile(`(?:^|[^\pL\pN])(?:(?:с|со)\s+(\d{1,2})\s+(?:по|до)\s+)?(\d{1,2})\s*$`)
	scopeYear     = regexp.MustCompile(`(?:^|[^\pL\pN])(?:за|в)\s+(\d{4})\s+год\pL*(?:$|[^\pL\pN])`)
	lastDays      = regexp.MustCompile(`последни\pL*\s+(\d{1,4})\s+(?:день|дня|дней)`)
	calendarWeek  = regexp.MustCompile(`(прошл\pL*|предыдущ\pL*|эт\pL*|текущ\pL*)\s+недел\pL*`)
	calendarMonth = regexp.MustCompile(`(прошл\pL*|предыдущ\pL*|эт\pL*|текущ\pL*)\s+месяц\pL*`)
	week          = regexp.MustCompile(`за неделю|последни\pL*\s+семь\s+дней`)
	scopePurpose  = map[string]*regexp.Regexp{
		"diagnostics": regexp.MustCompile(`диагностик\pL*`),
		"extra":       regexp.MustCompile(`доп[ .-]*работ\pL*`),
		"final":       regexp.MustCompile(`(?:итогов\pL*|основн\pL*)\s+(?:ремонт|оплат|работ|счет)\pL*`),
	}
	revenueQuestion = regexp.MustCompile(`выручк\pL*|средн\pL*\s+чек\pL*|сколько\s+принес\pL*`)
	errScope        = errors.New("report scope mismatch")
)

type questionScope struct {
	period  Period
	purpose string
	revenue bool
}

func scopeFor(question string, today time.Time) (questionScope, error) {
	text := strings.ReplaceAll(strings.ToLower(question), "ё", "е")
	scope := questionScope{revenue: revenueQuestion.MatchString(text)}
	for purpose, pattern := range scopePurpose {
		if pattern.MatchString(text) {
			if scope.purpose != "" {
				return questionScope{}, errScope
			}
			scope.purpose = purpose
		}
	}
	period, err := scopePeriod(text, dateIn(today, time.UTC))
	scope.period = period
	return scope, err
}
func (s questionScope) allows(tool string, p parameters) bool {
	if s.revenue && tool != "revenue" {
		return false
	}
	if !s.period.Start.IsZero() && (!s.period.Start.Equal(p.period.Start) || !s.period.End.Equal(p.period.End)) {
		return false
	}
	return s.purpose == "" || (tool == "extra_work" && s.purpose == "extra") || p.text["purpose"] == s.purpose
}
func nInt(s string) int { n, _ := strconv.Atoi(s); return n }
func scopePeriod(text string, today time.Time) (Period, error) {
	dates := scopeDate.FindAllString(text, -1)
	if len(dates) > 0 {
		if len(dates) > 2 {
			return Period{}, errScope
		}
		var parsed []time.Time
		for _, value := range dates {
			layout := time.DateOnly
			if strings.Contains(value, ".") {
				layout = "2.1.2006"
			}
			t, err := time.Parse(layout, value)
			if err != nil || t.Year() < 1 {
				return Period{}, errScope
			}
			parsed = append(parsed, t)
		}
		if parsed[0].After(parsed[len(parsed)-1]) {
			return Period{}, errScope
		}
		return Period{parsed[0], parsed[len(parsed)-1].AddDate(0, 0, 1)}, nil
	}
	months := scopeMonth.FindAllStringSubmatchIndex(text, -1)
	if len(months) > 1 {
		return Period{}, errScope
	}
	if len(months) == 1 {
		found := months[0]
		month := time.January
		for i, pattern := range monthNames {
			if regexp.MustCompile(`^(?:` + pattern + `)$`).MatchString(text[found[2]:found[3]]) {
				month = time.Month(i + 1)
				break
			}
		}
		year := today.Year()
		if found[4] >= 0 {
			year = nInt(text[found[4]:found[5]])
		} else if month > today.Month() {
			year--
		}
		if year < 1 {
			return Period{}, errScope
		}
		start := time.Date(year, month, 1, 0, 0, 0, 0, time.UTC)
		if match := scopeDays.FindStringSubmatch(text[:found[2]]); match != nil {
			first, last := nInt(match[1]), nInt(match[2])
			if match[1] == "" {
				prefix := strings.Fields(text[:strings.LastIndex(text[:found[2]], match[2])])
				if len(prefix) > 0 {
					switch prefix[len(prefix)-1] {
					case "с", "со", "до", "по":
						return Period{}, errScope
					}
				}
				first = last
			}
			if first < 1 || first > last || last > start.AddDate(0, 1, -1).Day() {
				return Period{}, errScope
			}
			return Period{start.AddDate(0, 0, first-1), start.AddDate(0, 0, last)}, nil
		}
		return Period{start, start.AddDate(0, 1, 0)}, nil
	}
	if match := scopeYear.FindStringSubmatch(text); match != nil {
		year := nInt(match[1])
		if year < 1 || year == 9999 {
			return Period{}, errScope
		}
		start := time.Date(year, 1, 1, 0, 0, 0, 0, time.UTC)
		return Period{start, start.AddDate(1, 0, 0)}, nil
	}
	if match := calendarMonth.FindStringSubmatch(text); match != nil {
		first := today.AddDate(0, 0, 1-today.Day())
		if previous(match[1]) {
			first = first.AddDate(0, -1, 0)
		}
		return Period{first, first.AddDate(0, 1, 0)}, nil
	}
	if match := lastDays.FindStringSubmatch(text); match != nil {
		end := today.AddDate(0, 0, 1)
		return Period{end.AddDate(0, 0, -nInt(match[1])), end}, nil
	}
	if match := calendarWeek.FindStringSubmatch(text); match != nil {
		monday := today.AddDate(0, 0, -(int(today.Weekday())+6)%7)
		if previous(match[1]) {
			monday = monday.AddDate(0, 0, -7)
		}
		return Period{monday, monday.AddDate(0, 0, 7)}, nil
	}
	if week.MatchString(text) {
		return Period{today.AddDate(0, 0, -6), today.AddDate(0, 0, 1)}, nil
	}
	for _, word := range strings.FieldsFunc(text, pythonSpace) {
		switch strings.Trim(word, ".,?!") {
		case "вчера":
			return Period{today.AddDate(0, 0, -1), today}, nil
		case "сегодня":
			return Period{today, today.AddDate(0, 0, 1)}, nil
		}
	}
	return Period{}, nil
}
func previous(text string) bool {
	return strings.HasPrefix(text, "прошл") || strings.HasPrefix(text, "предыдущ")
}
