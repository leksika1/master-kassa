package llm

import (
	"regexp"
	"strings"
	"unicode"

	"github.com/leksika1/master-kassa/go/internal/codifier"
	"github.com/shopspring/decimal"
)

var (
	clauses = regexp.MustCompile(`[;\n!?]|[,\.]\s+|\s+и\s+`)
	digits  = regexp.MustCompile(`[+−-]?\d+(?:[.,]\d+)?`)
	words   = regexp.MustCompile(`^(ноль|один|одна|одно|одну|два|две|три|четыре|пять|шесть|семь|восемь|девять|десять|полтора|полторы)$`)
	spoken  = map[string]string{"ноль": "0", "один": "1", "одна": "1", "одно": "1", "одну": "1", "два": "2", "две": "2",
		"три": "3", "четыре": "4", "пять": "5", "шесть": "6", "семь": "7", "восемь": "8", "девять": "9", "десять": "10", "полтора": "1.5", "полторы": "1.5"}
	ambiguous = regexp.MustCompile(`(?:^|\s)(?:несколько|около|примерно|пар[ауые]|пол|половин\pL*|дюжин\pL*|\pL*надцать|\pL*дцать|сорок|\pL*десят|сто|\pL*сот|тысяч\pL*|до|от|свыше|меньше|больше)(?:\s|$)`)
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
	return quantityFromRemainder(strings.TrimSpace(matches.ReplaceAllString(match, " ")), item)
}

func quantityFromRemainder(text string, item codifier.Item) (decimal.Decimal, bool) {
	norm := codifier.Normalize(text)
	if ambiguous.MatchString(norm) {
		return decimal.Zero, false
	}
	numberLocations := digits.FindAllStringIndex(text, -1)
	var numbers []string
	after := ""
	for _, loc := range numberLocations {
		numbers = append(numbers, text[loc[0]:loc[1]])
		after = strings.TrimSpace(text[loc[1]:])
	}
	fields := strings.FieldsFunc(text, func(r rune) bool { return !unicode.IsLetter(r) })
	for i := 0; i < len(fields); i++ {
		field := fields[i]
		if words.MatchString(field) {
			number := spoken[field]
			if i+2 < len(fields) && fields[i+1] == "с" && fields[i+2] == "половиной" {
				value, _ := decimal.NewFromString(number)
				number = value.Add(decimal.RequireFromString("0.5")).String()
				i += 2
			}
			numbers = append(numbers, number)
			after = strings.Join(fields[i+1:], " ")
		}
	}
	if len(numbers) == 0 {
		return decimal.NewFromInt(1), item.AllowsQuantity(decimal.NewFromInt(1))
	}
	if len(numbers) != 1 {
		return decimal.Zero, false
	}
	unit := strings.ToLower(item.Unit)
	pattern := unitForms[unit]
	if pattern == "" {
		pattern = regexp.QuoteMeta(unit)
	}
	if after != "" && !regexp.MustCompile(`^(?:`+pattern+`)(?:$|[\s.!?,;])`).MatchString(after) {
		return decimal.Zero, false
	}
	q, err := decimal.NewFromString(strings.NewReplacer(",", ".", "−", "-").Replace(numbers[0]))
	return q, err == nil && item.AllowsQuantity(q)
}
