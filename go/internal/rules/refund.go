package rules

import (
	"context"
	"crypto/sha256"
	"fmt"
	"reflect"
	"slices"
	"strings"

	"github.com/jackc/pgx/v5"
	"github.com/leksika1/master-kassa/go/internal/db"
	"github.com/leksika1/master-kassa/go/internal/domain"
	"github.com/leksika1/master-kassa/go/internal/mcp"
	"github.com/shopspring/decimal"
	"time"
)

const externalRefundReconciliation = "external_refund_reconciliation"

func (g *Guard) reserveRefund(ctx context.Context, q db.Queryer, order *db.Order, c command, key string) (mcp.Object, error) {
	business, err := db.GetBusiness(ctx, q, order.BusinessID)
	if err != nil {
		return nil, err
	}
	approval, err := db.GetApproval(ctx, q, c.ApprovalID)
	if err != nil {
		return nil, err
	}
	if !recorded(approval, order, time.Now()) || approval.Type != domain.OwnerRefund ||
		approval.Purpose != domain.Refund || !slices.Contains(business.Owners, approval.Actor) || !detailID(approval, "payment_op_id", c.PaymentOpID) {
		return nil, Violation("owner")
	}
	if !equalAmount(approval.Amount, c.Amount) {
		return nil, Violation("amount")
	}
	payment, err := db.GetPayment(ctx, q, c.PaymentOpID)
	if err != nil {
		return nil, err
	}
	if !refundable(order, payment) {
		return nil, Violation("refund_payment")
	}
	indexes := lineIndexes(approval.Details["line_indexes"], len(payment.Receipt.Items), true)
	if indexes == nil || !reflect.DeepEqual(receiptSubset(payment.Receipt, indexes), c.Receipt) {
		return nil, Violation("receipt")
	}
	if err := g.checkRefundBalance(ctx, q, order, payment, c.Amount, indexes); err != nil {
		return nil, err
	}

	description, ok := approval.Details["description"].(string)
	if !ok {
		description = "Возврат по заказу"
	}
	suffix := " · MK:" + key
	chars := []rune(description)
	description = string(chars[:min(len(chars), 250-len([]rune(suffix)))]) + suffix
	approval.Details["refund_description_sent"] = description
	if _, err := q.Exec(ctx, "update approvals set details=$2 where id=$1", approval.ID, approval.Details); err != nil {
		return nil, err
	}
	return mcp.Object{"payment_id": payment.PaymentID, "amount": domain.AmountOf(c.Amount), "receipt": c.Receipt, "description": description}, nil
}

func refundable(order *db.Order, payment *db.Operation) bool {
	return payment != nil && payment.OrderID == order.ID && payment.Status == domain.Succeeded && payment.PaymentID != ""
}
func receiptSubset(r domain.Receipt, indexes []int) domain.Receipt {
	items := make([]domain.ReceiptItem, 0, len(indexes))
	for _, i := range indexes {
		items = append(items, r.Items[i])
	}
	r.Items = items
	return r
}
func lineIndexes(value any, length int, unique bool) []int {
	raw, ok := value.([]any)
	if !ok || len(raw) == 0 {
		return nil
	}
	output := make([]int, 0, len(raw))
	seen := map[int]bool{}
	for _, n := range raw {
		i, ok := domain.Int(n)
		if !ok || i < 0 || i >= length || unique && seen[i] {
			return nil
		}
		output = append(output, i)
		seen[i] = true
	}
	return output
}
func externalRefundKey(paymentID int, refundID string) string {
	return fmt.Sprintf("%d:%x", paymentID, sha256.Sum256([]byte(refundID)))
}

func (g *Guard) CheckRefundBalance(ctx context.Context, q db.Queryer, orderID, paymentID int, amount decimal.Decimal, indexes []int) error {
	order, err := db.LockOrder(ctx, q, orderID)
	if err != nil {
		return err
	}
	payment, err := db.GetPayment(ctx, q, paymentID)
	if err != nil {
		return err
	}
	if order == nil || !refundable(order, payment) {
		return Violation("refund_payment")
	}
	return g.checkRefundBalance(ctx, q, order, payment, amount, indexes)
}

func (g *Guard) checkRefundBalance(ctx context.Context, q db.Queryer, order *db.Order, payment *db.Operation, amount decimal.Decimal, indexes []int) error {
	external, err := g.externalRefunds(ctx, q, order, payment)
	if err != nil {
		return err
	}
	type localRefund struct {
		id      *string
		key     string
		amount  decimal.Decimal
		details db.Object
	}
	rows, err := q.Query(ctx, `select r.refund_id,r.idempotency_key,r.amount,a.details from refund_ops r join approvals a on a.id=r.approval_id
 where r.payment_op_id=$1 and r.status in ('reserved','unknown','pending','succeeded')`, payment.ID)
	local, err := db.All(rows, err, func(row db.Scanner) (localRefund, error) {
		var x localRefund
		err := row.Scan(&x.id, &x.key, &x.amount, &x.details)
		return x, err
	})
	if err != nil {
		return err
	}
	committed := decimal.Zero
	localIDs := make(map[string]bool)
	for _, row := range local {
		if row.id != nil {
			localIDs[*row.id] = true
		}
	}
	type signature struct{ description, amount string }
	unlinked := make(map[signature][]string)
	for id, row := range external {
		description, ok := row["description"].(string)
		if !localIDs[id] && ok {
			sum, _ := domain.ParseAmount(row["amount"])
			key := signature{description, sum.StringFixed(2)}
			unlinked[key] = append(unlinked[key], id)
		}
	}
	for _, row := range local {
		if row.id != nil && external[*row.id] != nil {
			continue
		}
		if description, ok := row.details["refund_description_sent"].(string); row.id == nil && ok &&
			strings.HasSuffix(description, " · MK:"+row.key) {
			matches := unlinked[signature{description, row.amount.StringFixed(2)}]
			if len(matches) == 1 && !localIDs[matches[0]] {
				localIDs[matches[0]] = true
				continue
			}
		}
		committed = committed.Add(row.amount)
	}
	occupied := map[int]bool{}
	unresolved := false
	for id, row := range external {
		amount, _ := domain.ParseAmount(row["amount"])
		committed = committed.Add(amount)
		if localIDs[id] {
			continue
		}
		event := externalRefundKey(payment.ID, id)
		resolution, err := db.EventApproval(ctx, q, order.ID, externalRefundReconciliation, event)
		if err != nil {
			return err
		}
		var manual []int
		if resolution != nil && equalAmount(resolution.Amount, amount) && detailID(resolution, "payment_op_id", payment.ID) && resolution.Details["refund_id"] == id {
			manual = lineIndexes(resolution.Details["line_indexes"], len(payment.Receipt.Items), true)
		}
		receipt := g.externalRefundLines(ctx, q, order, payment, row)
		if receipt != nil || manual != nil {
			for _, i := range append(receipt, manual...) {
				occupied[i] = true
			}
			continue
		}
		unresolved = true
		business, err := db.GetBusiness(ctx, q, order.BusinessID)
		if err != nil {
			return err
		}
		for _, owner := range business.Owners {
			if err := db.Notify(ctx, q, order.ID, &owner, "external_refund_review", fmt.Sprintf("%s:%d", event, owner),
				db.Object{"payment_op_id": payment.ID, "refund_id": id}); err != nil {
				return err
			}
		}
	}
	if committed.Add(amount).GreaterThan(payment.Amount) {
		return Violation("refund_balance")
	}
	if unresolved {
		return Violation("refund_external_review")
	}
	for _, i := range indexes {
		if occupied[i] {
			return Violation("refund_lines")
		}
	}
	for _, row := range local {
		previous := lineIndexes(row.details["line_indexes"], len(payment.Receipt.Items), false)
		if previous == nil {
			return Violation("refund_read")
		}
		for _, i := range indexes {
			if slices.Contains(previous, i) {
				return Violation("refund_lines")
			}
		}
	}
	return nil
}

func (g *Guard) externalRefunds(ctx context.Context, q db.Queryer, order *db.Order, payment *db.Operation) (map[string]mcp.Object, error) {
	if !refundable(order, payment) {
		return nil, Violation("refund_payment")
	}
	verified, err := g.read(ctx, q, "get_payment", mcp.Object{"id": payment.PaymentID}, &order.ID)
	if err != nil {
		return nil, Violation("refund_read")
	}
	amount, err := domain.ParseAmount(verified["amount"])
	if err != nil {
		return nil, Violation("refund_read")
	}
	if verified["id"] != payment.PaymentID || verified["status"] != domain.Succeeded || !amount.Equal(payment.Amount) {
		return nil, Violation("refund_payment")
	}
	refunds := map[string]mcp.Object{}
	seen := map[string]bool{}
	args := mcp.Object{"payment_id": payment.PaymentID, "limit": 100}
	for range 20 {
		page, err := g.read(ctx, q, "get_refunds_list", args, &order.ID)
		if err != nil {
			return nil, Violation("refund_read")
		}
		rows, _ := mcp.Items(page)
		for _, row := range rows {
			if row["payment_id"] != payment.PaymentID {
				return nil, Violation("refund_read")
			}
			if row["status"] == domain.Canceled {
				continue
			}
			id := mcp.Text(row, "id")
			if prior := refunds[id]; prior != nil && !reflect.DeepEqual(prior, row) {
				return nil, Violation("refund_read")
			}
			refunds[id] = row
		}
		cursor := mcp.Text(page, "next_cursor")
		if cursor == "" {
			return refunds, nil
		}
		if seen[cursor] {
			break
		}
		seen[cursor] = true
		args["next_cursor"] = cursor
	}
	return nil, Violation("refund_read")
}

func (g *Guard) externalRefundLines(ctx context.Context, q db.Queryer, order *db.Order, payment *db.Operation, refund mcp.Object) []int {
	args := mcp.Object{"refund_id": refund["id"], "limit": 100}
	seen := map[string]bool{}
	var receipt mcp.Object
	for range 20 {
		page, err := g.read(ctx, q, "get_receipts", args, &order.ID)
		if err != nil {
			return nil
		}
		rows, _ := mcp.Items(page)
		for _, row := range rows {
			providerPayment, hasPayment := row["payment_id"]
			if row["refund_id"] != refund["id"] || row["type"] != "refund" || hasPayment && providerPayment != payment.PaymentID {
				return nil
			}
			if row["status"] == domain.Canceled {
				continue
			}
			if receipt != nil || row["status"] != domain.Succeeded && row["status"] != domain.Pending {
				return nil
			}
			receipt = row
		}
		if page["next_cursor"] == nil {
			return matchReceiptLines(payment, refund, receipt)
		}
		cursor := mcp.Text(page, "next_cursor")
		if cursor == "" || seen[cursor] {
			return nil
		}
		seen[cursor] = true
		args["cursor"] = cursor
	}
	return nil
}

func matchReceiptLines(payment *db.Operation, refund, receipt mcp.Object) []int {
	rows, err := mcp.Items(receipt)
	if err != nil || len(rows) == 0 {
		return nil
	}
	quantities := map[int]decimal.Decimal{}
	var indexes []int
	total := decimal.Zero
	for _, row := range rows {
		price, priceErr := domain.ParseAmount(row["amount"])
		quantity, qtyErr := domain.Decimal(row["quantity"])
		if priceErr != nil || qtyErr != nil || !quantity.IsPositive() {
			return nil
		}
		match := -1
		for i, original := range payment.Receipt.Items {
			originalPrice, err := domain.ParseAmount(original.Amount)
			if err != nil {
				return nil
			}
			if row["description"] == original.Description && price.Equal(originalPrice) {
				if match != -1 {
					return nil
				}
				match = i
			}
		}
		if match == -1 {
			return nil
		}
		if _, seen := quantities[match]; !seen {
			indexes = append(indexes, match)
		}
		quantities[match] = quantities[match].Add(quantity)
		if quantities[match].GreaterThan(decimal.NewFromInt(payment.Receipt.Items[match].Quantity)) {
			return nil
		}
		total = total.Add(price.Mul(quantity))
	}
	amount, err := domain.ParseAmount(refund["amount"])
	if err != nil || !total.Equal(amount) {
		return nil
	}
	return indexes
}

func (g *Guard) ReconcileExternalRefund(ctx context.Context, businessID, paymentID int, refundID string, indexes []int, action HumanAction) error {
	return g.DB.Tx(ctx, func(q pgx.Tx) error {
		payment, err := db.GetPayment(ctx, q, paymentID)
		if err != nil {
			return err
		}
		if payment == nil {
			return Violation("owner")
		}
		order, err := db.LockOrder(ctx, q, payment.OrderID)
		if err != nil {
			return err
		}
		business, err := db.GetBusiness(ctx, q, businessID)
		if err != nil {
			return err
		}
		if order == nil || order.BusinessID != businessID || !slices.Contains(business.Owners, action.Actor) {
			return Violation("owner")
		}
		refunds, err := g.externalRefunds(ctx, q, order, payment)
		if err != nil {
			return err
		}
		refund := refunds[refundID]
		var local bool
		if err := q.QueryRow(ctx, "select exists(select 1 from refund_ops where refund_id=$1)", refundID).Scan(&local); err != nil {
			return err
		}
		if refund == nil || local {
			return Violation("refund_payment")
		}
		valid := make([]any, len(indexes))
		for i, index := range indexes {
			valid[i] = index
		}
		if lineIndexes(valid, len(payment.Receipt.Items), true) == nil {
			return Violation("receipt")
		}
		indexes = slices.Clone(indexes)
		slices.Sort(indexes)
		if actual := g.externalRefundLines(ctx, q, order, payment, refund); actual != nil && !slices.Equal(actual, indexes) {
			return Violation("refund_external_review")
		}
		amount, _ := domain.ParseAmount(refund["amount"])
		covered := decimal.Zero
		for _, item := range receiptSubset(payment.Receipt, indexes).Items {
			price, err := domain.ParseAmount(item.Amount)
			if err != nil {
				return Violation("receipt")
			}
			covered = covered.Add(price.Mul(decimal.NewFromInt(item.Quantity)))
		}
		if covered.LessThan(amount) {
			return Violation("amount")
		}
		key := externalRefundKey(payment.ID, refundID)
		existing, err := db.EventApproval(ctx, q, order.ID, externalRefundReconciliation, key)
		if err != nil {
			return err
		}
		if existing != nil {
			if !equalAmount(existing.Amount, amount) || !slices.Equal(lineIndexes(existing.Details["line_indexes"], len(payment.Receipt.Items), true), indexes) {
				return Violation("refund_external_review")
			}
			return nil
		}
		approval, err := Approval(order.ID, action, externalRefundReconciliation, domain.Refund, &amount,
			db.Object{"payment_op_id": payment.ID, "refund_id": refundID, "line_indexes": indexes})
		if err != nil {
			return err
		}
		approval.Event = key
		if _, err = db.InsertApproval(ctx, q, approval); err != nil {
			return err
		}
		return db.Audit(ctx, q, "refund_reconcile", &order.ID, true, "owner_mapped_external_refund")
	})
}
