package llm

import (
	"regexp"
	"strings"
	"unicode"
	"unicode/utf8"

	"github.com/leksika1/master-kassa/go/internal/codifier"
	"github.com/shopspring/decimal"
)

var (
	clauses       = regexp.MustCompile(`[;\n!?]|[,\.]\s+|\s+и\s+`)
	quantityWords = regexp.MustCompile(`\pL+`)
	quantityBound = regexp.MustCompile(`(?:^|[^\pL\pN_])(?:до|от|свыше|меньше|больше)\s*$`)
	digits        = regexp.MustCompile(`[+−-]?\d+(?:[.,]\d+)?`)
	words         = regexp.MustCompile(`^(ноль|один|одна|одно|одну|два|две|три|четыре|пять|шесть|семь|восемь|девять|десять|полтора|полторы)$`)
	spoken        = map[string]string{"ноль": "0", "один": "1", "одна": "1", "одно": "1", "одну": "1", "два": "2", "две": "2",
		"три": "3", "четыре": "4", "пять": "5", "шесть": "6", "семь": "7", "восемь": "8", "девять": "9", "десять": "10", "полтора": "1.5", "полторы": "1.5"}
	ambiguous = regexp.MustCompile(`(?:^|\s)(?:несколько|около|примерно|пар[ауые]|пол|поллитра|половин\pL*|дюжин\pL*|десятк\pL*|\pL*надцать|\pL*дцать|сорок|\pL*десят|сто|\pL*сот|тысяч\pL*)(?:\s|$)`)
	unitForms = map[string]string{"л": `л|литр(?:а|ов|у|ом|е)?`, "н/ч": `н\s*/\s*ч|нормо[ -]?час(?:а|ов)?`, "шт": `шт|штук(?:а|и|у)?`,
		"комплект": `комплект(?:а|ов)?`, "ось": `ось|оси|осей`, "услуга": `услуг(?:а|и|у)?`}
)

func inferQuantity(transcript, source string, item codifier.Item) (decimal.Decimal, bool) {
	phrase := " " + codifier.Normalize(source) + " "
	terms := append([]string{item.Code, item.Name}, item.Synonyms...)
	alternatives := make([]string, 0, len(terms))
	for _, term := range terms {
		normalized := codifier.Normalize(term)
		alternatives = append(alternatives, strings.ReplaceAll(regexp.QuoteMeta(normalized), " ", `[^\pL\pN_]+`))
	}
	matches := regexp.MustCompile(`(?:^|[^\pL\pN_])(?:` + strings.Join(alternatives, "|") + `)(?:$|[^\pL\pN_])`)
	text := strings.ReplaceAll(strings.ToLower(transcript), "ё", "е")
	match := ""
	for _, clause := range clauses.Split(text, -1) {
		if strings.Contains(" "+codifier.Normalize(clause)+" ", phrase) && matches.MatchString(clause) {
			if match != "" {
				return decimal.Zero, false
			}
			match = clause
		}
	}
	if match == "" {
		return decimal.Zero, false
	}
	q, ok := requestedQuantity(strings.TrimSpace(matches.ReplaceAllString(match, " ")), item.Unit, true)
	return q, ok && item.AllowsQuantity(q)
}

// RequestedQuantity returns the single explicit quantity supported by a customer's text.
func RequestedQuantity(text, unit string) (decimal.Decimal, bool) {
	return requestedQuantity(text, unit, false)
}

func requestedQuantity(text, unit string, implicit bool) (decimal.Decimal, bool) {
	text = strings.ReplaceAll(strings.ToLower(text), "ё", "е")
	numberLocations := digits.FindAllStringIndex(text, -1)
	type number struct {
		value      string
		start, end int
	}
	var numbers []number
	for _, loc := range numberLocations {
		before, _ := utf8.DecodeLastRuneInString(text[:loc[0]])
		if unicode.IsLetter(before) || unicode.IsDigit(before) || strings.ContainsRune("_.+−-", before) {
			continue
		}
		numbers = append(numbers, number{text[loc[0]:loc[1]], loc[0], loc[1]})
	}
	fields := quantityWords.FindAllStringIndex(text, -1)
	for i := 0; i < len(fields); i++ {
		start, end := fields[i][0], fields[i][1]
		field := text[start:end]
		if !words.MatchString(field) {
			continue
		}
		value := spoken[field]
		if i+2 < len(fields) && text[end:fields[i+2][1]] == " с половиной" {
			qty, _ := decimal.NewFromString(value)
			value = qty.Add(decimal.RequireFromString("0.5")).String()
			i += 2
			end = fields[i][1]
		}
		numbers = append(numbers, number{value, start, end})
	}
	if len(numbers) == 0 && implicit && !ambiguous.MatchString(codifier.Normalize(text)) && strings.IndexFunc(text, unicode.IsDigit) < 0 {
		return decimal.NewFromInt(1), true
	}
	if len(numbers) != 1 || quantityBound.MatchString(text[:numbers[0].start]) {
		return decimal.Zero, false
	}
	after := strings.TrimSpace(text[numbers[0].end:])
	if ambiguous.MatchString(codifier.Normalize(text[:numbers[0].start] + " " + after)) {
		return decimal.Zero, false
	}
	unit = strings.ToLower(unit)
	pattern := unitForms[unit]
	if pattern == "" {
		pattern = regexp.QuoteMeta(unit)
	}
	if after != "" && !regexp.MustCompile(`^(?:`+pattern+`)(?:$|[\s.!?,;])`).MatchString(after) {
		return decimal.Zero, false
	}
	q, err := decimal.NewFromString(strings.NewReplacer(",", ".", "−", "-").Replace(numbers[0].value))
	return q, err == nil
}
