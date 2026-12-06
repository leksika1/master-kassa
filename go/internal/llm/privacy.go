package llm

import (
	"encoding/json"
	"regexp"
	"slices"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	"golang.org/x/text/unicode/norm"
)

var privateData = []*regexp.Regexp{
	regexp.MustCompile("(?i)[\\pL\\pN_.!#$%&'*+/=?^" + "\x60" + "{|}~-]+@[\\pL\\pN_-]+(?:\\.[\\pL\\pN_-]+)+"),
	regexp.MustCompile(`\d{3}-\d{3}-\d{3}[ -]\d{2}`),
	regexp.MustCompile(`(?i)(?:t\.me/|@)[a-z\d_]{4,}\b`),
	regexp.MustCompile(`(?i)[A-HJ-NPR-Z\d]{10}\d{7}`),
	regexp.MustCompile(`(?i)[АВЕКМНОРСТУХABEKMHOPCTYX][ -]?\d{3}[ -]?[АВЕКМНОРСТУХABEKMHOPCTYX]{2}[ -]?\d{2,3}`),
	regexp.MustCompile(`(?i)(?:telegram\s*id|tg\s*id|инн|снилс|паспорт|cvc|cvv|карта|card)\s*[:№#]?\s*\**\d(?:[ -]?\d){2,19}`),
	regexp.MustCompile(`(?i)(?:адрес(?: проживания)?|address)\s*:\s*[^;\n]+`),
	regexp.MustCompile(`(?i:фио|ф\.и\.о\.|меня зовут|мо[её] имя|my name is|имя клиента)\s*[:—-]?\s*[А-ЯЁA-Z][а-яёa-z-]+(?:\s+[А-ЯЁA-Z][а-яёa-z-]+){0,2}`),
	regexp.MustCompile(`[А-ЯЁ][а-яё-]+\s+[А-ЯЁ][а-яё-]+\s+[А-ЯЁ][а-яё-]+(?:ович|евич|овна|евна|ична)`),
	regexp.MustCompile(`[А-ЯЁ][а-яё-]+\s+[А-ЯЁ][а-яё-]+(?:ов|ова|ев|ева|ин|ина|ский|ская|енко)`),
}

var phone = regexp.MustCompile(`(^|[^\pL\pN])(?:\+?\d[ ().\-–—]*){9,19}\d([^\pL\pN]|$)`)
var calendarDate = regexp.MustCompile(`\b(?:\d{4}-\d{2}-\d{2}|\d{2}\.\d{2}\.\d{4})\b`)

func redactPhones(value string) string {
	var masked strings.Builder
	start := 0
	isWord := func(r rune) bool { return r == '_' || unicode.IsLetter(r) || unicode.IsNumber(r) }
	for _, match := range calendarDate.FindAllStringIndex(value, -1) {
		from, to := match[0], match[1]
		before, _ := utf8.DecodeLastRuneInString(value[:from])
		after, _ := utf8.DecodeRuneInString(value[to:])
		if isWord(before) || isWord(after) {
			continue
		}
		token := value[from:to]
		layout := time.DateOnly
		if strings.Contains(token, ".") {
			layout = "02.01.2006"
		}
		date, err := time.Parse(layout, token)
		if err != nil || date.Year() < 1 {
			continue
		}
		masked.WriteString(phone.ReplaceAllString(value[start:from], "${1}[redacted]${2}"))
		masked.WriteString(token)
		start = to
	}
	masked.WriteString(phone.ReplaceAllString(value[start:], "${1}[redacted]${2}"))
	return masked.String()
}
func Mask(value string) string { return MaskKnown(value) }
func MaskKnown(value string, known ...string) string {
	value = strings.Map(func(r rune) rune {
		if unicode.Is(unicode.Cf, r) {
			return -1
		}
		return r
	}, norm.NFKC.String(value))
	slices.SortStableFunc(known, func(a, b string) int { return len(b) - len(a) })
	for _, term := range known {
		if term = strings.TrimSpace(term); term != "" {
			p := regexp.MustCompile(`(?i)(^|[^\pL\pN_])` + regexp.QuoteMeta(norm.NFKC.String(term)) + `([^\pL\pN_]|$)`)
			value = p.ReplaceAllString(value, "${1}[redacted]${2}")
		}
	}
	value = redactPhones(privateData[0].ReplaceAllString(value, "[redacted]"))
	for _, p := range privateData[1:] {
		value = p.ReplaceAllString(value, "[redacted]")
	}
	return value
}
func (c Client) clean(value string) string {
	if c.Redact != "" {
		value = strings.ReplaceAll(value, c.Redact, "[redacted]")
	}
	return Mask(value)
}

var jsonString = regexp.MustCompile(`"(?:[^"\\]|\\.)*"`)

func (c Client) cleanJSON(content string) string {
	if !json.Valid([]byte(content)) {
		return c.clean(content)
	}
	// Replace strings in place, preserving numeric precision and report metric order.
	return jsonString.ReplaceAllStringFunc(content, func(token string) string {
		var value string
		_ = json.Unmarshal([]byte(token), &value)
		clean := c.clean(value)
		if clean == value {
			return token
		}
		out, _ := json.Marshal(clean)
		return string(out)
	})
}
