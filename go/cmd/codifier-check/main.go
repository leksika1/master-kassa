package main

import (
	"fmt"
	"os"

	"github.com/leksika1/master-kassa/go/internal/codifier"
)

func main() {
	if len(os.Args) < 2 {
		fmt.Fprintln(os.Stderr, "Укажите YAML-файл кодификатора.")
		os.Exit(2)
	}
	failed := false
	for _, path := range os.Args[1:] {
		catalog, err := codifier.Load(path)
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			failed = true
			continue
		}
		fmt.Printf("%s — %d позиций\n", path, len(catalog.Items))
	}
	if failed {
		os.Exit(1)
	}
}
