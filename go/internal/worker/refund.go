package worker

import (
	"context"
	"fmt"
	"log/slog"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/leksika1/master-kassa/go/internal/db"
	"github.com/leksika1/master-kassa/go/internal/domain"
	"github.com/leksika1/master-kassa/go/internal/mcp"
)

const refundClockSkew = 2 * time.Minute
const refundMatchWindow = 10 * time.Minute

func (p *Poller) refunds(ctx context.Context) error {
	rows, err := p.DB.Query(ctx, "select "+db.RefundColumns+` from refund_ops r
 where exists(select 1 from work_orders w where w.id=r.work_order_id and w.business_id=$1)
 and ((status='reserved' and created_at<=$2) or (status='unknown' and refund_id is null)
  or (refund_id is not null and (status='pending' or
   (status='succeeded' and (receipt_status is null or receipt_status not in ('succeeded','canceled'))) or
   (status='canceled' and receipt_status is null)))) order by id`, p.BusinessID, time.Now().Add(-reservationTimeout))
	ops, err := db.All(rows, err, db.ScanRefund)
	if err != nil {
		return err
	}
	p.process(ctx, "RefundOp", ops, p.refund)
	return nil
}
func getRefund(ctx context.Context, q db.Queryer, id int) (*db.Operation, error) {
	return db.One(q.QueryRow(ctx, "select "+db.RefundColumns+" from refund_ops where id=$1", id), db.ScanRefund)
}
func (p *Poller) refund(ctx context.Context, observed db.Operation) error {
	if observed.Status == domain.Unknown || observed.Status == domain.Reserved {
		recovered, err := p.reconcileRefund(ctx, observed)
		if err != nil || recovered == nil {
			return err
		}
		observed = *recovered
	}
	result, err := p.get(ctx, "get_refund", observed.RefundID, observed.OrderID)
	if err != nil {
		return err
	}
	status, err := mcp.RefundStatus(result)
	amount, amountErr := domain.ParseAmount(result["amount"])
	if err != nil || amountErr != nil || result["id"] != observed.RefundID || !amount.Equal(observed.Amount) {
		return mcp.ErrResponse
	}
	receipt, err := p.receipt(ctx, observed.OrderID, "refund", observed.RefundID)
	if err != nil {
		slog.Warn("refund_receipt_unavailable", "operation_id", observed.ID)
	}
	return p.DB.Tx(ctx, func(q pgx.Tx) error {
		order, err := db.LockOrder(ctx, q, observed.OrderID)
		if err != nil {
			return err
		}
		op, err := getRefund(ctx, q, observed.ID)
		if err != nil || op == nil || order == nil || op.Key != observed.Key {
			return err
		}
		payment, err := db.GetPayment(ctx, q, op.PaymentOpID)
		if err != nil {
			return err
		}
		if payment == nil || result["payment_id"] != payment.PaymentID {
			return mcp.ErrResponse
		}
		if (op.Status == domain.Succeeded || op.Status == domain.Canceled) && op.Status != status {
			return nil
		}
		op.Status = status
		if op.Result == nil {
			op.Result = db.Object{}
		}
		op.Result["status"] = status
		var finalized mcp.Object
		if status == domain.Canceled {
			op.ReceiptStatus = "not_applicable"
		} else if status == domain.Succeeded && receipt != nil && !terminalReceipt(op.ReceiptStatus) {
			op.ReceiptStatus = mcp.Text(receipt, "status")
			if terminalReceipt(op.ReceiptStatus) {
				finalized = receipt
			}
		}
		_, err = q.Exec(ctx, "update refund_ops set status=$2,receipt_status=nullif($3,''),result=$4 where id=$1", op.ID, status, op.ReceiptStatus, op.Result)
		if err != nil || status == domain.Pending {
			return err
		}
		return refundNotices(ctx, q, order, op, finalized)
	})
}
func refundDescription(details db.Object) string {
	if sent := mcp.Text(details, "refund_description_sent"); sent != "" {
		return sent
	}
	description, ok := details["description"].(string)
	if !ok {
		description = "Возврат по заказу"
	}
	chars := []rune(description)
	return string(chars[:min(len(chars), 250)])
}
func (p *Poller) reconcileRefund(ctx context.Context, observed db.Operation) (*db.Operation, error) {
	var payment *db.Operation
	var approval *db.Approval
	err := p.DB.Tx(ctx, func(q pgx.Tx) error {
		if _, err := db.LockOrder(ctx, q, observed.OrderID); err != nil {
			return err
		}
		op, err := getRefund(ctx, q, observed.ID)
		if err != nil || op == nil || op.Key != observed.Key || op.RefundID != "" {
			return err
		}
		switch op.Status {
		case domain.Reserved:
			if time.Since(op.Created) < reservationTimeout {
				return nil
			}
			if _, err = q.Exec(ctx, "update refund_ops set status='unknown' where id=$1", op.ID); err != nil {
				return err
			}
		case domain.Unknown:
		default:
			return nil
		}
		payment, err = db.GetPayment(ctx, q, op.PaymentOpID)
		if err != nil {
			return err
		}
		approval, err = db.GetApproval(ctx, q, op.ApprovalID)
		return err
	})
	if err != nil || payment == nil || approval == nil {
		return nil, err
	}
	description := refundDescription(approval.Details)
	match, sent, err := p.findRefund(ctx, observed, payment.PaymentID, description)
	if err != nil {
		return nil, err
	}
	var recovered *db.Operation
	err = p.DB.Tx(ctx, func(q pgx.Tx) error {
		order, err := db.LockOrder(ctx, q, observed.OrderID)
		if err != nil {
			return err
		}
		op, err := getRefund(ctx, q, observed.ID)
		if err != nil || order == nil || op == nil || op.Key != observed.Key || op.Status != domain.Unknown || op.RefundID != "" {
			return err
		}
		if match != nil {
			var linked, ambiguous bool
			if err = q.QueryRow(ctx, "select exists(select 1 from refund_ops where refund_id=$1)", match["id"]).Scan(&linked); err != nil {
				return err
			}
			if mcp.Text(approval.Details, "refund_description_sent") == "" {
				ambiguous, err = legacyConflict(ctx, q, *op, description, sent)
				if err != nil {
					return err
				}
			}
			if !linked && !ambiguous {
				op.RefundID = mcp.Text(match, "id")
				op.Status = mcp.Text(match, "status")
				op.Result = match
				if _, err = q.Exec(ctx, "update refund_ops set refund_id=$2,status=$3,result=$4 where id=$1", op.ID, op.RefundID, op.Status, match); err != nil {
					return err
				}
				recovered = op
				return db.Audit(ctx, q, "refund_reconcile", &order.ID, true, "provider_refund_matched")
			}
		}
		business, err := db.GetBusiness(ctx, q, order.BusinessID)
		if err != nil {
			return err
		}
		for _, owner := range business.Owners {
			if err = db.Notify(ctx, q, order.ID, &owner, "refund_manual", fmt.Sprintf("%d:%d", op.ID, owner), db.Object{
				"claim_id": approval.Details["claim_id"], "amount": op.Amount.StringFixed(2), "operation_key": op.Key,
			}); err != nil {
				return err
			}
		}
		return nil
	})
	return recovered, err
}
func legacyConflict(ctx context.Context, q db.Queryer, op db.Operation, description string, sent time.Time) (bool, error) {
	rows, err := q.Query(ctx, `select a.details from refund_ops r join approvals a on a.id=r.approval_id
 where r.id<>$1 and r.payment_op_id=$2 and r.amount=$3 and r.refund_id is null and r.status in ('reserved','unknown')
 and r.created_at between $4 and $5`, op.ID, op.PaymentOpID, op.Amount, sent.Add(-refundMatchWindow), sent.Add(refundClockSkew))
	peers, err := db.All(rows, err, func(row db.Scanner) (db.Object, error) { var d db.Object; err := row.Scan(&d); return d, err })
	if err != nil {
		return false, err
	}
	for _, peer := range peers {
		if refundDescription(peer) == description {
			return true, nil
		}
	}
	return false, nil
}
func (p *Poller) findRefund(ctx context.Context, op db.Operation, paymentID, description string) (mcp.Object, time.Time, error) {
	if paymentID == "" {
		return nil, time.Time{}, nil
	}
	start, end := op.Created.Add(-refundClockSkew), op.Created.Add(refundMatchWindow)
	args := mcp.Object{"payment_id": paymentID, "limit": 100, "created_at_gte": iso(start), "created_at_lte": iso(end)}
	seen := map[string]bool{}
	var match mcp.Object
	var sentAt time.Time
	for range 20 {
		page, err := p.Guard.Read(ctx, "get_refunds_list", args, &op.OrderID)
		if err != nil {
			return nil, time.Time{}, err
		}
		rows, _ := mcp.Items(page)
		for _, row := range rows {
			if row["payment_id"] != paymentID || row["description"] != description {
				continue
			}
			amount, err := domain.ParseAmount(row["amount"])
			if err != nil {
				return nil, time.Time{}, nil
			}
			if !amount.Equal(op.Amount) {
				continue
			}
			sent := providerTime(row["created_at"])
			if sent == nil {
				return nil, time.Time{}, nil
			}
			if sent.Before(start) || sent.After(end) {
				continue
			}
			result, err := mcp.WriteResult("create_refund", row, op.Amount, "")
			if err != nil || match != nil && match["id"] != result["id"] {
				return nil, time.Time{}, nil
			}
			match, sentAt = result, *sent
		}
		cursor := mcp.Text(page, "next_cursor")
		if cursor == "" {
			return match, sentAt, nil
		}
		if seen[cursor] {
			break
		}
		seen[cursor] = true
		args["next_cursor"] = cursor
	}
	return nil, time.Time{}, nil
}
func refundNotices(ctx context.Context, q db.Queryer, order *db.Order, op *db.Operation, receipt mcp.Object) error {
	approval, err := db.GetApproval(ctx, q, op.ApprovalID)
	if err != nil {
		return err
	}
	business, err := db.GetBusiness(ctx, q, order.BusinessID)
	if err != nil {
		return err
	}
	client, err := db.GetClient(ctx, q, order.ClientID)
	if err != nil {
		return err
	}
	claimID := approval.Details["claim_id"]
	var message any
	if id, ok := domain.Int(claimID); ok {
		claim, err := db.GetApproval(ctx, q, id)
		if err != nil {
			return err
		}
		if claim != nil {
			client.TG = &claim.Actor
			message = claim.Details["client_text"]
		}
	}
	recipients := map[int64]bool{}
	for _, owner := range business.Owners {
		recipients[owner] = true
	}
	if client.TG != nil {
		recipients[*client.TG] = true
	}
	for recipient := range recipients {
		var clientText any
		if client.TG != nil && recipient == *client.TG {
			clientText = message
		}
		if err := db.Notify(ctx, q, order.ID, &recipient, "refund_status", fmt.Sprintf("%d:%s:%d", op.ID, op.Status, recipient), db.Object{
			"claim_id": claimID, "amount": op.Amount.StringFixed(2), "status": op.Status, "message": clientText,
		}); err != nil {
			return err
		}
		if receipt != nil {
			if err := db.Notify(ctx, q, order.ID, &recipient, "refund_receipt", fmt.Sprintf("%d:%d", op.ID, recipient), db.Object{
				"claim_id": claimID, "status": receipt["status"], "fiscal": receipt["fiscal_document_number"],
			}); err != nil {
				return err
			}
		}
	}
	return nil
}
