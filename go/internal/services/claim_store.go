package services

import (
	"context"
	"encoding/json"
	"time"

	"errors"
	"github.com/jackc/pgx/v5"
	"github.com/leksika1/master-kassa/go/internal/claims"
	"github.com/leksika1/master-kassa/go/internal/db"
	"github.com/leksika1/master-kassa/go/internal/domain"
	"github.com/leksika1/master-kassa/go/internal/rules"
	"github.com/shopspring/decimal"
)

type ClaimStore struct{ DB *db.Store }
type claimTx struct {
	ctx context.Context
	q   pgx.Tx
}

func ClaimMoney(value decimal.Decimal) claims.Money { return claims.Money(value.Shift(2).IntPart()) }
func rubles(value claims.Money) decimal.Decimal     { return decimal.New(int64(value), -2) }

func (s ClaimStore) ClientOrders(ctx context.Context, business, actor int64) ([]claims.OrderChoice, error) {
	rows, err := s.DB.Query(ctx, `select w.id,a.description from work_orders w join clients c on c.id=w.client_id
  join assets a on a.id=w.asset_id where w.business_id=$1 and c.tg_id=$2 order by w.id desc limit 30`, business, actor)
	return db.All(rows, err, func(row db.Scanner) (claims.OrderChoice, error) {
		var c claims.OrderChoice
		err := row.Scan(&c.ID, &c.Asset)
		return c, err
	})
}
func (s ClaimStore) Transaction(ctx context.Context, work func(claims.Tx) error) error {
	return s.DB.Tx(ctx, func(q pgx.Tx) error { return work(claimTx{ctx, q}) })
}
func (s ClaimStore) PendingInvestigations(ctx context.Context, business int64, expired time.Time) ([]claims.InvestigationRef, error) {
	rows, err := s.DB.Query(ctx, `select a.work_order_id,a.id from approvals a join work_orders w on w.id=a.work_order_id
  where w.business_id=$1 and a.type='client_claim' and a.created_at<=$2
    and a.details->>'state'='review' and a.details->>'version'='1'
    and not exists(select 1 from notifications n where n.work_order_id=a.work_order_id
      and n.kind='claim_proposal' and n.data->>'claim_id'=a.id::text)
  order by a.id limit 50`, business, expired)
	return db.All(rows, err, func(row db.Scanner) (claims.InvestigationRef, error) {
		var ref claims.InvestigationRef
		err := row.Scan(&ref.OrderID, &ref.ID)
		return ref, err
	})
}
func (t claimTx) HasProposalCard(order, claim int64) (bool, error) {
	var found bool
	err := t.q.QueryRow(t.ctx, `select exists(select 1 from notifications where work_order_id=$1
  and kind='claim_proposal' and data->>'claim_id'=$2::bigint::text)`, order, claim).Scan(&found)
	return found, err
}
func (s ClaimStore) RefundCandidates(ctx context.Context, business int64, stale time.Time) ([]claims.RefundOp, error) {
	rows, err := s.DB.Query(ctx, "select "+db.RefundColumns+` from refund_ops r where
  exists(select 1 from work_orders w where w.id=r.work_order_id and w.business_id=$1) and
  ((r.refund_id is null and (r.status='unknown' or r.status='reserved' and r.created_at<=$2)) or
  (r.refund_id is not null and (r.status='pending' or r.status='succeeded' and coalesce(r.receipt_status,'') not in ('succeeded','canceled')
  or r.status='canceled' and (r.receipt_status is null or r.receipt_status='not_applicable'
  and (r.result::jsonb->'claim_cancellation_handled') is distinct from 'true'::jsonb)))) order by r.id`, business, stale)
	return db.All(rows, err, scanClaimRefund)
}
func (t claimTx) Business(id int64, lock bool) (*claims.Business, error) {
	query := "select id,owner_tg_ids,master_tg_ids from businesses where id=$1"
	if lock {
		query += " for update"
	}
	return db.One(t.q.QueryRow(t.ctx, query, id), func(row db.Scanner) (claims.Business, error) {
		var b claims.Business
		err := row.Scan(&b.ID, &b.OwnerIDs, &b.MasterIDs)
		return b, err
	})
}
func (t claimTx) Order(id int64, lock bool) (*claims.Order, error) {
	query := `select w.id,w.business_id,coalesce(c.tg_id,0),w.master_tg_id,w.status,w.created_at,w.diagnostics_done_at,w.done_at,c.name,coalesce(c.email,''),coalesce(c.phone,'')
  from work_orders w join clients c on c.id=w.client_id where w.id=$1`
	if lock {
		query += " for update of w"
	}
	return db.One(t.q.QueryRow(t.ctx, query, id), func(row db.Scanner) (claims.Order, error) {
		var o claims.Order
		err := row.Scan(&o.ID, &o.BusinessID, &o.ClientTelegramID, &o.MasterTelegramID, &o.Status, &o.CreatedAt, &o.DiagnosticsDoneAt, &o.DoneAt, &o.ClientName, &o.ClientEmail, &o.ClientPhone)
		return o, err
	})
}
func toFields(value any) (claims.Fields, error) {
	data, err := json.Marshal(value)
	if err != nil {
		return nil, err
	}
	var fields claims.Fields
	err = json.Unmarshal(data, &fields)
	return fields, err
}
func fromFields(fields claims.Fields) (db.Object, error) {
	data, err := json.Marshal(fields)
	if err != nil {
		return nil, err
	}
	var out db.Object
	err = db.Decode(data, &out)
	return out, err
}
func claimApproval(a *db.Approval, err error) (*claims.Approval, error) {
	if a == nil {
		return nil, err
	}
	details, err := toFields(a.Details)
	out := claims.Approval{ID: int64(a.ID), OrderID: int64(a.OrderID), Type: a.Type, Purpose: a.Purpose, CreatedAt: a.Created,
		ValidUntil: a.Expires, Details: details, HumanAction: claims.HumanAction{Actor: a.Actor, MessageID: a.MessageID, EventKey: a.Event, Text: a.Text}}
	if a.Amount != nil {
		v := ClaimMoney(*a.Amount)
		out.Amount = &v
	}
	return &out, err
}
func (t claimTx) Approval(id int64) (*claims.Approval, error) {
	return claimApproval(db.GetApproval(t.ctx, t.q, int(id)))
}
func (t claimTx) ClaimByMessage(business, actor int64, event string) (*claims.Approval, error) {
	return claimApproval(db.One(t.q.QueryRow(t.ctx, "select "+db.ApprovalColumns+` from approvals a
  where a.type='client_claim' and a.actor_tg_id=$2 and a.event_key=$3 and exists(
   select 1 from work_orders w where w.id=a.work_order_id and w.business_id=$1) order by a.id limit 1`, business, actor, event), db.ScanApproval))
}
func (t claimTx) ApprovalForEvent(order int64, kind, key string) (*claims.Approval, error) {
	return claimApproval(db.EventApproval(t.ctx, t.q, int(order), kind, key))
}
func (t claimTx) InsertApproval(a claims.Approval) (int64, error) {
	details, err := fromFields(a.Details)
	if err != nil {
		return 0, err
	}
	out := db.Approval{OrderID: int(a.OrderID), Type: a.Type, Purpose: a.Purpose, Actor: a.Actor, MessageID: a.MessageID,
		Event: a.EventKey, Text: a.Text, Created: a.CreatedAt, Expires: a.ValidUntil, Details: details}
	if a.Amount != nil {
		v := rubles(*a.Amount)
		out.Amount = &v
	}
	id, err := db.InsertApproval(t.ctx, t.q, out)
	return int64(id), err
}
func (t claimTx) SaveApproval(a claims.Approval) error {
	_, err := t.q.Exec(t.ctx, "update approvals set details=$2,valid_until=$3 where id=$1", a.ID, a.Details, a.ValidUntil)
	return err
}
func scanClaimPayment(row db.Scanner) (claims.Payment, error) {
	var p claims.Payment
	var amount decimal.Decimal
	err := row.Scan(&p.ID, &p.OrderID, &p.MasterApprovalID, &p.Status, &p.Purpose, &p.PaymentID, &amount, &p.Receipt, &p.CreatedAt, &p.ProviderPaidAt)
	p.Amount = ClaimMoney(amount)
	return p, err
}

const claimPaymentCols = "id,work_order_id,master_approval_id,status,purpose,coalesce(payment_id,''),amount,receipt,created_at,provider_paid_at"

func (t claimTx) Payment(id int64) (*claims.Payment, error) {
	return db.One(t.q.QueryRow(t.ctx, "select "+claimPaymentCols+" from payment_ops where id=$1", id), scanClaimPayment)
}
func (t claimTx) Payments(order int64) ([]claims.Payment, error) {
	rows, err := t.q.Query(t.ctx, "select "+claimPaymentCols+" from payment_ops where work_order_id=$1 order by id", order)
	return db.All(rows, err, scanClaimPayment)
}
func (t claimTx) EstimateLines(order, approval int64) ([]claims.EstimateLine, error) {
	rows, err := db.Lines(t.ctx, t.q, int(order), "approval_id=$2", approval)
	lines := make([]claims.EstimateLine, 0, len(rows))
	for _, l := range rows {
		lines = append(lines, claims.EstimateLine{Code: l.Code, Name: l.Name, Unit: l.Unit,
			PaymentSubject: l.PaymentSubject, QuantityMilli: l.Quantity.Shift(3).IntPart(), UnitPrice: ClaimMoney(l.UnitPrice), Total: ClaimMoney(l.Total), VATCode: l.VATCode})
	}
	return lines, err
}
func (t claimTx) ExtraCompletions(order int64) (map[int64]time.Time, error) {
	rows, err := t.q.Query(t.ctx, `select (details->>'master_approval_id')::bigint,min(created_at) from approvals
  where work_order_id=$1 and type='extra_completion' and purpose='extra'
  and jsonb_typeof(details::jsonb->'master_approval_id')='number' group by 1`, order)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := make(map[int64]time.Time)
	for rows.Next() {
		var id int64
		var at time.Time
		if err := rows.Scan(&id, &at); err != nil {
			return nil, err
		}
		out[id] = at
	}
	return out, rows.Err()
}
func scanClaimRefund(row db.Scanner) (claims.RefundOp, error) {
	o, err := db.ScanRefund(row)
	if err != nil {
		return claims.RefundOp{}, err
	}
	result, err := toFields(o.Result)
	return claims.RefundOp{ID: int64(o.ID), OrderID: int64(o.OrderID), PaymentOpID: int64(o.PaymentOpID), ApprovalID: int64(o.ApprovalID),
		Key: o.Key, RefundID: o.RefundID, Status: o.Status, ReceiptStatus: o.ReceiptStatus, Amount: ClaimMoney(o.Amount), Result: result, CreatedAt: o.Created}, err
}
func (t claimTx) Refund(id int64) (*claims.RefundOp, error) {
	return db.One(t.q.QueryRow(t.ctx, "select "+db.RefundColumns+" from refund_ops where id=$1 for update", id), scanClaimRefund)
}
func (t claimTx) RefundExistsForApproval(id int64) (bool, error) {
	var found bool
	err := t.q.QueryRow(t.ctx, "select exists(select 1 from refund_ops where approval_id=$1)", id).Scan(&found)
	return found, err
}
func (t claimTx) RefundLinked(id string) (bool, error) {
	var found bool
	err := t.q.QueryRow(t.ctx, "select exists(select 1 from refund_ops where refund_id=$1)", id).Scan(&found)
	return found, err
}
func (t claimTx) UnlinkedRefunds(payment int64, amount claims.Money) ([]claims.RefundOp, error) {
	rows, err := t.q.Query(t.ctx, "select "+db.RefundColumns+` from refund_ops where payment_op_id=$1
  and amount=$2 and refund_id is null and status in ('reserved','unknown') order by id`, payment, rubles(amount))
	return db.All(rows, err, scanClaimRefund)
}
func (t claimTx) SaveRefund(o claims.RefundOp) error {
	_, err := t.q.Exec(t.ctx, `update refund_ops set refund_id=nullif($2,''),status=$3,result=$4,receipt_status=nullif($5,'') where id=$1`,
		o.ID, o.RefundID, o.Status, o.Result, o.ReceiptStatus)
	return err
}
func (t claimTx) AppendAudit(a claims.Audit) error {
	id := int(a.OrderID)
	return db.Audit(t.ctx, t.q, a.Tool, &id, a.Allowed, a.Reason)
}
func (t claimTx) Enqueue(n claims.Notification) error {
	fields, err := fromFields(n.Data)
	if err != nil {
		return err
	}
	return db.Enqueue(t.ctx, t.q, int(n.OrderID), n.Recipient, n.Key, n.Kind, fields)
}

type ClaimGuard struct{ Guard *rules.Guard }

func claimViolation(err error) error {
	var violation rules.Violation
	if errors.As(err, &violation) {
		return &claims.GuardViolation{Reason: string(violation)}
	}
	return err
}
func (g ClaimGuard) CheckRefundBalance(ctx context.Context, tx claims.Tx, o claims.Order, p claims.Payment, amount claims.Money, indexes []int) error {
	return claimViolation(g.Guard.CheckRefundBalance(ctx, tx.(claimTx).q, int(o.ID), int(p.ID), rubles(amount), indexes))
}
func (g ClaimGuard) CreateRefund(ctx context.Context, c claims.RefundCommand) (claims.Fields, error) {
	var receipt domain.Receipt
	if err := db.Decode(c.Receipt, &receipt); err != nil {
		return nil, err
	}
	result, err := g.Guard.CreateRefund(ctx, rules.Refund{OrderID: int(c.OrderID), ApprovalID: int(c.ApprovalID), PaymentOpID: int(c.PaymentOpID), Amount: rubles(c.Amount), Receipt: receipt})
	if err != nil {
		return nil, claimViolation(err)
	}
	return toFields(result)
}
func (g ClaimGuard) ReconcileExternalRefund(ctx context.Context, business, payment int64, id string, indexes []int, a claims.HumanAction) error {
	return claimViolation(g.Guard.ReconcileExternalRefund(ctx, int(business), int(payment), id, indexes, rules.HumanAction{Actor: a.Actor, MessageID: a.MessageID, Event: a.EventKey, Text: a.Text}))
}
