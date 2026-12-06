package codifier

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/leksika1/master-kassa/go/internal/domain"
	"github.com/shopspring/decimal"
)

func TestCatalogs(t *testing.T) {
	for path, count := range map[string]int{"auto_service.yaml": 30, "appliance_repair.yaml": 15} {
		t.Run(path, func(t *testing.T) {
			c, err := Load(filepath.Join("..", "..", "..", "codifiers", path))
			if err != nil {
				t.Fatal(err)
			}
			if len(c.Items) != count || c.Diagnostics.Code == "" {
				t.Fatalf("unexpected catalog: %d items", len(c.Items))
			}
			if _, err := c.Estimate([]domain.Request{{Code: c.Diagnostics.Code, Quantity: decimal.RequireFromString("0.0001")}}); err == nil {
				t.Fatal("accepted excess quantity precision")
			}
		})
	}
}
func TestCatalogRejectsInvalidYAML(t *testing.T) {
	src, err := os.ReadFile(filepath.Join("..", "..", "..", "codifiers", "auto_service.yaml"))
	if err != nil {
		t.Fatal(err)
	}
	for _, input := range []string{
		"business: {}\n" + string(src), string(src) + "\nunknown: 1",
		strings.Replace(string(src), "tax_system_code: 2", "tax_system_code: \"2\"", 1),
	} {
		if input == string(src) {
			continue
		}
		if _, err := parse([]byte(input)); err == nil {
			t.Fatal("accepted invalid YAML")
		}
	}
}
