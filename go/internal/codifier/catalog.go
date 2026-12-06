package codifier

import (
	"bytes"
	"fmt"
	"io"
	"os"
	"regexp"
	"strings"
	"unicode/utf8"

	"github.com/leksika1/master-kassa/go/internal/domain"
	"github.com/shopspring/decimal"
	"gopkg.in/yaml.v3"
)

type Money struct{ decimal.Decimal }

func (m *Money) UnmarshalYAML(node *yaml.Node) error {
	if node.Kind != yaml.ScalarNode || (node.Tag != "!!str" && node.Tag != "!!int" && node.Tag != "!!float") {
		return fmt.Errorf("line %d: invalid amount", node.Line)
	}
	value, err := decimal.NewFromString(strings.ReplaceAll(strings.TrimSpace(node.Value), "_", ""))
	if err != nil || !value.IsZero() && !domain.ValidMoney(value) {
		return fmt.Errorf("line %d: invalid amount", node.Line)
	}
	m.Decimal = value
	return nil
}

type Quantity struct{ decimal.Decimal }

func (q *Quantity) UnmarshalYAML(node *yaml.Node) error {
	if node.Kind != yaml.ScalarNode || (node.Tag != "!!str" && node.Tag != "!!int" && node.Tag != "!!float") {
		return fmt.Errorf("line %d: invalid quantity", node.Line)
	}
	amount, err := decimal.NewFromString(strings.TrimSpace(node.Value))
	if err != nil || !domain.ValidQuantity(amount) {
		return fmt.Errorf("line %d: invalid quantity", node.Line)
	}
	q.Decimal = amount
	return nil
}

type Business struct {
	Name                 string `yaml:"name"`
	Niche                string `yaml:"niche"`
	TaxSystemCode        int    `yaml:"tax_system_code"`
	DefaultLimit         *Money `yaml:"default_limit"`
	OwnerRefundThreshold *Money `yaml:"owner_refund_threshold"`
}
type Item struct {
	Code           string    `yaml:"code"`
	Name           string    `yaml:"name"`
	Synonyms       []string  `yaml:"synonyms"`
	Unit           string    `yaml:"unit"`
	Price          Money     `yaml:"price"`
	VATCode        int       `yaml:"vat_code"`
	PaymentSubject string    `yaml:"payment_subject"`
	Category       string    `yaml:"category"`
	MinQuantity    *Quantity `yaml:"min_quantity"`
	MaxQuantity    *Quantity `yaml:"max_quantity"`
	Diagnostics    bool      `yaml:"diagnostics"`
}
type Warranty struct {
	Days              *int   `yaml:"days"`
	Conditions        string `yaml:"conditions"`
	RefundCalculation string `yaml:"refund_calculation"`
}
type Messages struct {
	Welcome      string `yaml:"welcome"`
	ObjectPrompt string `yaml:"object_prompt"`
}
type Catalog struct {
	Business    Business            `yaml:"business"`
	Items       []Item              `yaml:"items"`
	Warranty    map[string]Warranty `yaml:"warranty"`
	Messages    Messages            `yaml:"messages"`
	ByCode      map[string]Item     `yaml:"-"`
	Synonyms    map[string]string   `yaml:"-"`
	Diagnostics Item                `yaml:"-"`
}

var words = regexp.MustCompile(`[\pL\pN_]+`)
var codePattern = regexp.MustCompile(`^[A-Z0-9_]{1,32}$`)

func Normalize(text string) string {
	text = strings.NewReplacer("ё", "е", "ß", "ss", "ς", "σ").Replace(strings.ToLower(text))
	return strings.Join(words.FindAllString(text, -1), " ")
}

func Load(path string) (*Catalog, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	c, err := parse(data)
	if err != nil {
		return nil, fmt.Errorf("%s: %w", path, err)
	}
	return c, nil
}

func parse(data []byte) (*Catalog, error) {
	var root yaml.Node
	decoder := yaml.NewDecoder(bytes.NewReader(data))
	if err := decoder.Decode(&root); err != nil {
		return nil, err
	}
	if err := decoder.Decode(new(yaml.Node)); err != io.EOF {
		return nil, fmt.Errorf("expected one YAML document")
	}
	if err := checkKeys(&root); err != nil {
		return nil, err
	}
	var c Catalog
	decoder = yaml.NewDecoder(bytes.NewReader(data))
	decoder.KnownFields(true)
	if err := decoder.Decode(&c); err != nil {
		return nil, err
	}
	if err := c.validate(); err != nil {
		return nil, err
	}
	return &c, nil
}

func checkKeys(node *yaml.Node) error {
	if node.Kind == yaml.MappingNode {
		seen := map[string]bool{}
		for i := 0; i < len(node.Content); i += 2 {
			key, value := node.Content[i], node.Content[i+1]
			if key.Tag != "!!str" || seen[key.Value] {
				return fmt.Errorf("invalid or duplicate key %q on line %d", key.Value, key.Line)
			}
			seen[key.Value] = true
			switch key.Value {
			case "vat_code", "tax_system_code", "days":
				if value.Tag != "!!int" {
					return fmt.Errorf("expected integer on line %d", value.Line)
				}
			case "name", "niche", "code", "category", "payment_subject", "conditions", "refund_calculation", "welcome", "object_prompt", "unit":
				if value.Tag != "!!str" {
					return fmt.Errorf("expected text on line %d", value.Line)
				}
			case "synonyms":
				for _, synonym := range value.Content {
					if synonym.Tag != "!!str" {
						return fmt.Errorf("expected synonym text on line %d", synonym.Line)
					}
				}
			}
		}
	}
	for _, child := range node.Content {
		if err := checkKeys(child); err != nil {
			return err
		}
	}
	return nil
}

func validText(value *string, limit int) bool {
	*value = strings.TrimSpace(*value)
	return *value != "" && utf8.RuneCountInString(*value) <= limit
}

func (c *Catalog) validate() error {
	b := &c.Business
	if !validText(&b.Name, 128) || !validText(&b.Niche, 128) || b.TaxSystemCode < 1 || b.TaxSystemCode > 6 || b.DefaultLimit == nil || b.OwnerRefundThreshold == nil ||
		!validText(&c.Messages.Welcome, 500) || !validText(&c.Messages.ObjectPrompt, 500) {
		return fmt.Errorf("Некорректные настройки сервиса или сообщений")
	}
	warranty := map[string]Warranty{}
	for key, w := range c.Warranty {
		if w.Days == nil || *w.Days < 0 || *w.Days > 3650 || !validText(&w.Conditions, 2000) || strings.TrimSpace(w.RefundCalculation) != "whole_item" {
			return fmt.Errorf("Некорректная гарантия категории %s", key)
		}
		w.RefundCalculation = strings.TrimSpace(w.RefundCalculation)
		warranty[strings.TrimSpace(key)] = w
	}
	c.Warranty = warranty
	c.ByCode = map[string]Item{}
	c.Synonyms = map[string]string{}
	for i := range c.Items {
		item := &c.Items[i]
		item.Code = strings.TrimSpace(item.Code)
		item.PaymentSubject = strings.TrimSpace(item.PaymentSubject)
		if !codePattern.MatchString(item.Code) || !validText(&item.Name, 128) || !validText(&item.Unit, 16) || !validText(&item.Category, 128) ||
			len(item.Synonyms) == 0 || !domain.ValidMoney(item.Price.Decimal) || item.VATCode < 1 || item.VATCode > 12 || !domain.SubjectValid(item.PaymentSubject) {
			return fmt.Errorf("Некорректная позиция %s", item.Code)
		}
		if _, ok := c.Warranty[item.Category]; !ok {
			return fmt.Errorf("%s: отсутствует гарантия категории %s", item.Code, item.Category)
		}
		if _, ok := c.ByCode[item.Code]; ok {
			return fmt.Errorf("Коды позиций должны быть уникальны")
		}
		for j := range item.Synonyms {
			if !validText(&item.Synonyms[j], 128) {
				return fmt.Errorf("%s: недопустимый синоним", item.Code)
			}
		}
		for _, phrase := range append([]string{item.Name}, item.Synonyms...) {
			term := Normalize(phrase)
			if term == "" {
				return fmt.Errorf("%s: синоним должен содержать буквы или цифры", item.Code)
			}
			if code := c.Synonyms[term]; code != "" && code != item.Code {
				return fmt.Errorf("Фраза «%s» относится к %s и %s", phrase, code, item.Code)
			}
			c.Synonyms[term] = item.Code
		}
		if item.MinQuantity != nil && item.MaxQuantity != nil && item.MinQuantity.GreaterThan(item.MaxQuantity.Decimal) {
			return fmt.Errorf("%s: min_quantity больше max_quantity", item.Code)
		}
		if item.Diagnostics {
			if c.Diagnostics.Code != "" {
				return fmt.Errorf("Отметьте ровно одну позицию diagnostics: true")
			}
			if !item.AllowsQuantity(decimal.NewFromInt(1)) {
				return fmt.Errorf("%s: диапазон диагностики должен включать 1", item.Code)
			}
			if item.PaymentSubject != "service" {
				return fmt.Errorf("Диагностика должна быть услугой")
			}
			c.Diagnostics = *item
		}
		c.ByCode[item.Code] = *item
	}
	if c.Diagnostics.Code == "" {
		return fmt.Errorf("Отметьте ровно одну позицию diagnostics: true")
	}
	return nil
}

func (i Item) AllowsQuantity(q decimal.Decimal) bool {
	return domain.ValidQuantity(q) && (i.MinQuantity == nil || q.GreaterThanOrEqual(i.MinQuantity.Decimal)) &&
		(i.MaxQuantity == nil || q.LessThanOrEqual(i.MaxQuantity.Decimal))
}

func (c *Catalog) CheckDraftQuantities(lines []domain.Line) error {
	totals := make(domain.QuantityTotals)
	for _, line := range lines {
		item, ok := c.ByCode[line.Code]
		if !ok {
			return fmt.Errorf("Неизвестный код «%s».", line.Code)
		}
		if !totals.Add(line.Code, line.Quantity, item.AllowsQuantity) {
			return fmt.Errorf("Недопустимое количество для «%s».", line.Code)
		}
		if line.Unit != item.Unit {
			return fmt.Errorf("Уточните единицу измерения для «%s».", line.Code)
		}
	}
	return nil
}

func (c *Catalog) Estimate(requests []domain.Request) ([]domain.Line, error) {
	if len(requests) < 1 || len(requests) > 100 {
		return nil, fmt.Errorf("В смете должно быть от 1 до 100 позиций.")
	}
	lines := make([]domain.Line, 0, len(requests))
	totals := make(domain.QuantityTotals)
	for _, request := range requests {
		item, ok := c.ByCode[request.Code]
		if !ok {
			return nil, fmt.Errorf("Неизвестный код «%s».", request.Code)
		}
		if !totals.Add(request.Code, request.Quantity, item.AllowsQuantity) {
			return nil, fmt.Errorf("Недопустимое количество для «%s».", request.Code)
		}
		total, err := domain.CheckLine(request.Code, request.Quantity, item.Price.Decimal)
		if err != nil {
			return nil, err
		}
		lines = append(lines, domain.Line{Code: item.Code, Name: item.Name, Quantity: request.Quantity, Unit: item.Unit,
			UnitPrice: item.Price.Decimal, Total: total, VATCode: item.VATCode, PaymentSubject: item.PaymentSubject})
	}
	if domain.Total(lines).GreaterThan(domain.MaxAmount) {
		return nil, fmt.Errorf("Итог сметы превышает допустимую сумму.")
	}
	return lines, nil
}
