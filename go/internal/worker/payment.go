package worker

import (
	"context"
	"fmt"
	"regexp"
	"strconv"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/leksika1/master-kassa/go/internal/db"
	"github.com/leksika1/master-kassa/go/internal/domain"
	"github.com/leksika1/master-kassa/go/internal/mcp"
	"github.com/leksika1/master-kassa/go/internal/services"
)

func (p *Poller) applyPayment(ctx context.Context, observed db.Operation, status, paymentID string, payment, receipt, checkout mcp.Object) error {
	return p.DB.Tx(ctx, func(q pgx.Tx) error {
		order, err := db.LockOrder(ctx, q, observed.OrderID)
		if err != nil {
			return err
		}
		op, err := db.GetPayment(ctx, q, observed.ID)
		if err != nil {
			return err
		}
		if op == nil || order == nil || op.Key != observed.Key || op.Status == domain.Canceled || op.Status == domain.Succeeded && status != domain.Succeeded {
			return nil
		}
		if checkout == nil {
			checkout = payment
		}
		if p.Observe != nil {
			p.Observe(op, status, payment, checkout)
		} else {
			observe(op, status, payment, checkout)
		}
		if terminalReceipt(op.ReceiptStatus) {
			_, err = q.Exec(ctx, "update payment_ops set provider_paid_at=$2,result=$3 where id=$1", op.ID, op.ProviderPaid, op.Result)
			return err
		}
		client, err := db.GetClient(ctx, q, order.ClientID)
		if err != nil {
			return err
		}
		if paymentID != "" && status == domain.Succeeded {
			if op.PaymentID != "" && op.PaymentID != paymentID {
				return mcp.ErrResponse
			}
			if op.InvoiceID != "" {
				var linked bool
				if err = q.QueryRow(ctx, "select exists(select 1 from payment_ops where payment_id=$2 and id<>$1)", op.ID, paymentID).Scan(&linked); err != nil {
					return err
				}
				if linked {
					return mcp.ErrResponse
				}
			}
			op.PaymentID = paymentID
		}
		op.Status = status
		switch status {
		case domain.Canceled:
			handled := false
			if p.PaymentFailed != nil {
				handled, err = p.PaymentFailed(ctx, q, *order, client, *op)
				if err != nil {
					return err
				}
			}
			if !handled {
				err = paymentFailed(ctx, q, order, client, op)
			}
			if err != nil {
				return err
			}
		case domain.Pending:
			if url := mcp.CheckoutURL(checkout); url != "" && mcp.CheckoutURL(op.Result) == "" {
				field := "confirmation_url"
				if op.InvoiceID != "" {
					field = "url"
				}
				if op.Result == nil {
					op.Result = db.Object{}
				}
				op.Result[field] = url
			}
			if err = services.ScheduleLink(ctx, q, order, client, op); err != nil {
				return err
			}
			if err = p.remind(ctx, q, order, client, op); err != nil {
				return err
			}
		case domain.Succeeded:
			if op.Reconciled == nil {
				if p.PaymentSucceeded != nil && op.Purpose == domain.Extra {
					err = p.PaymentSucceeded(ctx, q, client, *op, payment)
				} else {
					err = paymentSucceeded(ctx, q, order, client, op, payment)
				}
				if err != nil {
					return err
				}
				at := time.Now().UTC()
				op.Reconciled = &at
			}
			if receipt != nil {
				op.ReceiptStatus = mcp.Text(receipt, "status")
			}
			handled := false
			if p.PaymentReceipt != nil {
				handled, err = p.PaymentReceipt(ctx, q, *order, client, *op)
				if err != nil {
					return err
				}
			}
			if !handled {
				err = paymentReceiptNotices(ctx, q, order, client, op, receipt)
			}
			if err != nil {
				return err
			}
		}
		_, err = q.Exec(ctx, `update payment_ops set status=$2,payment_id=nullif($3,''),receipt_status=nullif($4,''),result=$5,
   reconciled_at=$6,reminded_at=$7,provider_paid_at=$8 where id=$1`, op.ID, op.Status, op.PaymentID, op.ReceiptStatus, op.Result, op.Reconciled, op.Reminded, op.ProviderPaid)
		return err
	})
}
func observe(op *db.Operation, status string, payment, checkout mcp.Object) {
	if status == domain.Succeeded && op.ProviderPaid == nil {
		op.ProviderPaid = providerTime(payment["captured_at"])
		if op.ProviderPaid == nil {
			op.ProviderPaid = providerTime(payment["paid_at"])
		}
	}
	expires := checkout["expires_at"]
	if op.InvoiceID == "" {
		expires = mcp.Child(checkout, "confirmation")["expires_at"]
	}
	expiry := providerTime(expires)
	expired := checkout["status"] == "expired" || mcp.Child(checkout, "cancellation_details")["reason"] == "expired_on_confirmation"
	if expiry != nil || expired {
		if op.Result == nil {
			op.Result = db.Object{}
		}
		if expiry != nil {
			op.Result["checkout_expires_at"] = iso(*expiry)
		}
		if expired {
			op.Result["checkout_expired"] = true
		}
	}
}
func paymentSucceeded(ctx context.Context, q db.Queryer, order *db.Order, client db.Client, op *db.Operation, payment mcp.Object) error {
	if op.Purpose == domain.Diagnostics && order.Status == domain.Accepted {
		if err := saveCard(ctx, q, client.ID, payment); err != nil {
			return err
		}
		if _, err := q.Exec(ctx, "update work_orders set status='diagnostics_paid' where id=$1", order.ID); err != nil {
			return err
		}
		key := strconv.Itoa(op.ID)
		details := db.Object{"amount": op.Amount.StringFixed(2)}
		if err := db.Notify(ctx, q, order.ID, client.TG, "diagnostics_paid_client", key, details); err != nil {
			return err
		}
		return db.Notify(ctx, q, order.ID, &order.Master, "diagnostics_paid_master", key, details)
	}
	if op.Purpose == domain.Final && order.Status == domain.Done {
		_, err := q.Exec(ctx, "update work_orders set status='paid' where id=$1", order.ID)
		return err
	}
	if op.Purpose == domain.Extra && op.Mode == "link" {
		return saveCard(ctx, q, client.ID, payment)
	}
	return nil
}

var last4Pattern = regexp.MustCompile(`^[0-9]{4}$`)
var maskedPattern = regexp.MustCompile(`[*•]+\s*([0-9]{4})\b`)

func saveCard(ctx context.Context, q db.Queryer, client int, payment mcp.Object) error {
	info := mcp.Child(payment, "payment_method")
	method := mcp.Text(payment, "payment_method_id")
	if method == "" && info["saved"] == true {
		method = mcp.Text(info, "id")
	}
	if method == "" || len([]rune(method)) > 128 || info["saved"] == false {
		return nil
	}
	last4 := mcp.Text(mcp.Child(info, "card"), "last4")
	if last4 == "" {
		last4 = mcp.Text(payment, "card_last4")
	}
	if !last4Pattern.MatchString(last4) {
		title := mcp.Text(info, "title")
		if title == "" {
			title = mcp.Text(payment, "payment_method_title")
		}
		last4 = ""
		if match := maskedPattern.FindStringSubmatch(title); match != nil {
			last4 = match[1]
		}
	}
	title := "Сохранённый способ оплаты"
	if last4 != "" {
		title = "Карта *" + last4
	}
	_, err := q.Exec(ctx, `insert into saved_payment_methods(client_id,payment_method_id,last4,title) values($1,$2,nullif($3,''),$4)
 on conflict(client_id) do update set payment_method_id=excluded.payment_method_id,last4=excluded.last4,title=excluded.title`, client, method, last4, title)
	return err
}
func paymentReceiptNotices(ctx context.Context, q db.Queryer, order *db.Order, client db.Client, op *db.Operation, receipt mcp.Object) error {
	key := strconv.Itoa(op.ID)
	details := db.Object{"purpose": op.Purpose, "amount": op.Amount.StringFixed(2)}
	switch op.ReceiptStatus {
	case domain.Succeeded:
		if err := db.Notify(ctx, q, order.ID, &order.Master, "paid_master", key, details); err != nil {
			return err
		}
		items := make([]db.Object, 0, len(op.Receipt.Items))
		for _, item := range op.Receipt.Items {
			items = append(items, db.Object{"description": item.Description, "quantity": item.Quantity, "price": item.Amount.Value})
		}
		details["items"], details["fiscal"] = items, receipt["fiscal_document_number"]
		return db.Notify(ctx, q, order.ID, client.TG, "paid_client", key, details)
	case domain.Canceled:
		if err := db.Notify(ctx, q, order.ID, &order.Master, "receipt_failed", key, details); err != nil {
			return err
		}
		return db.Notify(ctx, q, order.ID, client.TG, "receipt_failed_client", key, details)
	}
	return nil
}
func (p *Poller) remind(ctx context.Context, q db.Queryer, order *db.Order, client db.Client, op *db.Operation) error {
	at := time.Now().UTC()
	if at.Sub(op.Created) >= 3*p.ReminderAfter {
		return db.Notify(ctx, q, order.ID, &order.Master, "overdue", strconv.Itoa(op.ID), db.Object{"purpose": op.Purpose})
	}
	prior := op.Created
	if op.Reminded != nil {
		prior = *op.Reminded
	}
	url := mcp.CheckoutURL(op.Result)
	if at.Sub(prior) < p.ReminderAfter || url == "" {
		return nil
	}
	op.Reminded = &at
	return db.Notify(ctx, q, order.ID, client.TG, "reminder", fmt.Sprintf("%d:%s", op.ID, iso(at)),
		db.Object{"url": url, "operation_id": op.ID, "purpose": op.Purpose})
}
func paymentFailed(ctx context.Context, q db.Queryer, order *db.Order, client db.Client, op *db.Operation) error {
	key := strconv.Itoa(op.ID)
	method, err := db.GetMethod(ctx, q, client.ID)
	if err != nil {
		return err
	}
	if err = db.Notify(ctx, q, order.ID, &order.Master, "payment_failed_master", key, db.Object{"purpose": op.Purpose}); err != nil {
		return err
	}
	return db.Notify(ctx, q, order.ID, client.TG, "payment_failed_client", key, services.FailedCheckoutDetails(op, method))
}
