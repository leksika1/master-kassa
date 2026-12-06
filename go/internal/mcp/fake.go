package mcp

import (
	"context"
	"strconv"
	"sync"
	"time"

	"github.com/google/uuid"
	"github.com/leksika1/master-kassa/go/internal/domain"
)

type Fake struct {
	mu                                    sync.Mutex
	payments, invoices, refunds, receipts map[string]Object
	calls                                 map[string]int
	failures                              map[string]error
	cancellations                         map[string]bool
	ordered                               []string
}

func NewFake() *Fake {
	return &Fake{payments: map[string]Object{}, invoices: map[string]Object{}, refunds: map[string]Object{},
		receipts: map[string]Object{}, calls: map[string]int{}, failures: map[string]error{}, cancellations: map[string]bool{}}
}
func (f *Fake) Calls(tool string) int { f.mu.Lock(); defer f.mu.Unlock(); return f.calls[tool] }
func (f *Fake) FailNext(tool string, err error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.failures[tool] = err
}
func (f *Fake) CancelNext(tool string) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.cancellations[tool] = true
}

func (f *Fake) Request(_ context.Context, tool string, args Object) (Object, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.calls[tool]++
	if err := f.failures[tool]; err != nil {
		delete(f.failures, tool)
		return nil, err
	}
	copy, err := clone(args)
	if err != nil {
		return nil, ErrResponse
	}
	if copy == nil {
		copy = Object{}
	}
	var result Object
	id := Text(copy, "id")
	switch tool {
	case "create_payment":
		result = f.create(f.payments, copy, tool)
		if Text(result, "status") == domain.Pending {
			if Text(copy, "payment_method_id") != "" {
				if _, err := f.pay(Text(result, "id"), true); err != nil {
					return nil, err
				}
			} else {
				result["confirmation_url"] = "https://demo.invalid/pay/" + Text(result, "id")
			}
		}
	case "get_payment":
		result = f.payments[id]
	case "get_payments_list":
		result, err = f.list(f.payments, copy, "next_cursor")
	case "create_invoice":
		result = f.create(f.invoices, copy, tool)
		result["url"] = "https://demo.invalid/invoice/" + Text(result, "id")
	case "get_invoice":
		result = f.invoice(id)
	case "create_refund":
		result = f.create(f.refunds, copy, tool)
		if Text(result, "status") == domain.Pending {
			result["status"] = domain.Succeeded
			f.receipt(result, "refund")
		}
	case "get_refund":
		result = f.refunds[id]
	case "get_refunds_list":
		result, err = f.list(f.refunds, copy, "next_cursor")
	case "get_receipts":
		if Text(copy, "payment_id") != "" && Text(copy, "refund_id") != "" {
			return nil, ErrResponse
		}
		result, err = f.list(f.receipts, copy, "cursor")
	}
	if err != nil || result == nil {
		return nil, ErrUnavailable
	}
	return clone(result)
}

func (f *Fake) create(table map[string]Object, args Object, tool string) Object {
	id := uuid.NewString()
	args["id"], args["status"] = id, domain.Pending
	if f.cancellations[tool] {
		args["status"] = domain.Canceled
		delete(f.cancellations, tool)
	}
	table[id] = args
	f.ordered = append(f.ordered, id)
	return args
}
func (f *Fake) invoice(id string) Object {
	invoice := f.invoices[id]
	if Text(invoice, "status") == domain.Pending {
		if expiry, err := time.Parse(time.RFC3339, Text(invoice, "expires_at")); err == nil && !time.Now().Before(expiry) {
			invoice["status"] = domain.Canceled
		}
	}
	return invoice
}
func (f *Fake) list(table map[string]Object, args Object, cursor string) (Object, error) {
	rows := []any{}
	for _, id := range f.ordered {
		value := table[id]
		if value == nil {
			continue
		}
		matches := true
		for _, key := range []string{"payment_id", "refund_id", "status", "payment_method"} {
			if expected, ok := args[key]; ok && value[key] != expected {
				matches = false
				break
			}
		}
		if matches {
			rows = append(rows, value)
		}
	}
	limit, offset := 10, 0
	if args["limit"] != nil {
		var ok bool
		limit, ok = domain.Int(args["limit"])
		if !ok || limit < 1 {
			return nil, ErrResponse
		}
	}
	if raw, ok := args[cursor].(string); ok {
		var err error
		offset, err = strconv.Atoi(raw)
		if err != nil || offset < 0 {
			return nil, ErrResponse
		}
	}
	offset = min(offset, len(rows))
	end := offset + min(limit, len(rows)-offset)
	result := Object{"items": rows[offset:end]}
	if end < len(rows) {
		result["next_cursor"] = strconv.Itoa(end)
	}
	return result, nil
}
func (f *Fake) receipt(source Object, kind string) {
	data, _ := clone(Child(source, "receipt"))
	if data == nil {
		data = Object{}
	}
	id := uuid.NewString()
	data["id"], data["status"], data["type"] = id, domain.Succeeded, kind
	data["payment_id"] = source["id"]
	if kind == "refund" {
		data["payment_id"], data["refund_id"] = source["payment_id"], source["id"]
	}
	data["fiscal_document_number"] = strconv.Itoa(len(f.receipts) + 1)
	f.receipts[id] = data
	f.ordered = append(f.ordered, id)
}
func (f *Fake) Pay(id string, saveCard bool) (string, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.pay(id, saveCard)
}
func (f *Fake) pay(id string, saveCard bool) (string, error) {
	if invoice := f.invoice(id); invoice != nil {
		switch Text(invoice, "status") {
		case domain.Succeeded:
			return Text(Child(invoice, "payment_details"), "id"), nil
		case domain.Pending:
			payment := f.create(f.payments, Object{"amount": invoice["amount"], "receipt": invoice["receipt"]}, "invoice_payment")
			paymentID := Text(payment, "id")
			if _, err := f.pay(paymentID, false); err != nil {
				return "", err
			}
			invoice["status"], invoice["payment_details"] = domain.Succeeded, Object{"id": paymentID, "status": payment["status"]}
			return paymentID, nil
		default:
			return "", ErrUnavailable
		}
	}
	payment := f.payments[id]
	switch Text(payment, "status") {
	case domain.Succeeded:
		return id, nil
	case domain.Pending:
		payment["status"] = domain.Succeeded
		if saveCard && Text(payment, "save_payment_method") == "optional" {
			payment["payment_method_id"] = "card-" + id
			payment["payment_method"] = Object{"saved": true, "card": Object{"last4": "1234"}, "title": "Visa *1234"}
		}
		f.receipt(payment, "payment")
		return id, nil
	default:
		return "", ErrUnavailable
	}
}
func (f *Fake) Cancel(id string) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	value := f.payments[id]
	if value == nil {
		value = f.invoices[id]
	}
	if Text(value, "status") != domain.Pending {
		return ErrUnavailable
	}
	value["status"] = domain.Canceled
	return nil
}
