package db

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/leksika1/master-kassa/go/internal/domain"
	"github.com/shopspring/decimal"
)

type Queryer interface {
	Exec(context.Context, string, ...any) (pgconn.CommandTag, error)
	Query(context.Context, string, ...any) (pgx.Rows, error)
	QueryRow(context.Context, string, ...any) pgx.Row
}

type Scanner interface{ Scan(...any) error }

type Store struct{ *pgxpool.Pool }

func Open(ctx context.Context, url string) (*Store, error) {
	pool, err := pgxpool.New(ctx, url)
	if err != nil {
		return nil, errors.New("invalid PostgreSQL configuration")
	}
	if err = pool.Ping(ctx); err != nil {
		pool.Close()
		return nil, errors.New("PostgreSQL connection failed")
	}
	return &Store{pool}, nil
}

func (s *Store) Tx(ctx context.Context, fn func(pgx.Tx) error) error {
	tx, err := s.Begin(ctx)
	if err != nil {
		return err
	}
	defer func() {
		cleanup, cancel := context.WithTimeout(context.WithoutCancel(ctx), 3*time.Second)
		defer cancel()
		_ = tx.Rollback(cleanup)
	}()
	if err = fn(tx); err != nil {
		return err
	}
	return tx.Commit(ctx)
}

func One[T any](row Scanner, scan func(Scanner) (T, error)) (*T, error) {
	value, err := scan(row)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	return &value, nil
}

func All[T any](rows pgx.Rows, err error, scan func(Scanner) (T, error)) ([]T, error) {
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []T
	for rows.Next() {
		value, err := scan(rows)
		if err != nil {
			return nil, err
		}
		out = append(out, value)
	}
	return out, rows.Err()
}

type Object map[string]any

func Decode(data []byte, target any) error {
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.UseNumber()
	if err := decoder.Decode(target); err != nil {
		return err
	}
	if err := decoder.Decode(new(any)); err != io.EOF {
		return errors.New("expected a single JSON value")
	}
	return nil
}
func (m *Object) UnmarshalJSON(data []byte) error { return Decode(data, (*map[string]any)(m)) }

type Business struct {
	ID              int
	Name            string
	Owners, Masters []int64
	Tax             int
}

func GetBusiness(ctx context.Context, q Queryer, id int) (Business, error) {
	var b Business
	b.ID = id
	err := q.QueryRow(ctx, "select name,owner_tg_ids,master_tg_ids,tax_system_code from businesses where id=$1", id).Scan(&b.Name, &b.Owners, &b.Masters, &b.Tax)
	return b, err
}

type Order struct {
	ID, BusinessID, ClientID, AssetID, Tax, Revision int
	Master                                           int64
	Token, Status                                    string
	Unmatched                                        bool
	Created                                          time.Time
	Diagnosed, Done, Closed, Voice, VoiceLogged      *time.Time
}

const OrderColumns = "id,business_id,client_id,asset_id,tax_system_code,revision,master_tg_id,order_token,status,draft_has_unmatched,created_at,diagnostics_done_at,done_at,closed_at,voice_received_at,voice_link_logged_at"

func ScanOrder(row Scanner) (Order, error) {
	var o Order
	err := row.Scan(&o.ID, &o.BusinessID, &o.ClientID, &o.AssetID, &o.Tax, &o.Revision, &o.Master, &o.Token, &o.Status, &o.Unmatched, &o.Created, &o.Diagnosed, &o.Done, &o.Closed, &o.Voice, &o.VoiceLogged)
	return o, err
}
func LockOrder(ctx context.Context, q Queryer, id int) (*Order, error) {
	return One(q.QueryRow(ctx, "select "+OrderColumns+" from work_orders where id=$1 for update", id), ScanOrder)
}

type Client struct {
	ID      int
	TG      *int64
	Contact domain.Contact
}

func GetClient(ctx context.Context, q Queryer, id int) (Client, error) {
	var c Client
	c.ID = id
	err := q.QueryRow(ctx, "select tg_id,coalesce(email,''),coalesce(phone,'') from clients where id=$1", id).Scan(&c.TG, &c.Contact.Email, &c.Contact.Phone)
	return c, err
}

type EstimateLine struct {
	domain.Line
	ID, Revision int
	ApprovalID   *int
	Kind, Status string
}

const LineColumns = "id,revision,approval_id,kind,status,code,name,quantity,unit,unit_price,total,vat_code,payment_subject"

func ScanLine(row Scanner) (EstimateLine, error) {
	var l EstimateLine
	err := row.Scan(&l.ID, &l.Revision, &l.ApprovalID, &l.Kind, &l.Status, &l.Code, &l.Name, &l.Quantity, &l.Unit, &l.UnitPrice, &l.Total, &l.VATCode, &l.PaymentSubject)
	return l, err
}
func Lines(ctx context.Context, q Queryer, id int, condition string, args ...any) ([]EstimateLine, error) {
	rows, err := q.Query(ctx, "select "+LineColumns+" from estimate_lines where work_order_id=$1 and ("+condition+") order by id", append([]any{id}, args...)...)
	return All(rows, err, ScanLine)
}
func Snapshots(rows []EstimateLine) []domain.Line {
	lines := make([]domain.Line, 0, len(rows))
	for _, row := range rows {
		lines = append(lines, row.Line)
	}
	return lines
}
func InsertLine(ctx context.Context, q Queryer, orderID, revision int, line domain.Line) error {
	_, err := q.Exec(ctx, `insert into estimate_lines(work_order_id,revision,code,name,quantity,unit,unit_price,total,vat_code,payment_subject,kind,status)
 values($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,'base','proposed')`, orderID, revision, line.Code, line.Name, line.Quantity, line.Unit, line.UnitPrice, line.Total, line.VATCode, line.PaymentSubject)
	return err
}

type Approval struct {
	ID, OrderID      int
	Type, Purpose    string
	Amount           *decimal.Decimal
	Actor, MessageID int64
	Event, Text      string
	Created          time.Time
	Expires          *time.Time
	Details          Object
}

const approvalColumns = "id,work_order_id,type,purpose,amount,actor_tg_id,tg_message_id,event_key,raw_text,created_at,valid_until,details"

func scanApproval(row Scanner) (Approval, error) {
	var a Approval
	err := row.Scan(&a.ID, &a.OrderID, &a.Type, &a.Purpose, &a.Amount, &a.Actor, &a.MessageID, &a.Event, &a.Text, &a.Created, &a.Expires, &a.Details)
	return a, err
}
func GetApproval(ctx context.Context, q Queryer, id int) (*Approval, error) {
	return One(q.QueryRow(ctx, "select "+approvalColumns+" from approvals where id=$1", id), scanApproval)
}
func EventApproval(ctx context.Context, q Queryer, order int, kind, event string) (*Approval, error) {
	return One(q.QueryRow(ctx, "select "+approvalColumns+" from approvals where work_order_id=$1 and type=$2 and event_key=$3", order, kind, event), scanApproval)
}
func LatestPaymentConsent(ctx context.Context, q Queryer, order int, purpose string, standing bool) (*Approval, error) {
	return One(q.QueryRow(ctx, `select `+approvalColumns+` from approvals where work_order_id=$1
 and type='client_payment' and purpose=$2 and (not $3 or details::jsonb->'standing' = 'true'::jsonb)
 order by id desc limit 1`, order, purpose, standing), scanApproval)
}
func InsertApproval(ctx context.Context, q Queryer, a Approval) (int, error) {
	if a.Details == nil {
		a.Details = Object{}
	}
	var id int
	err := q.QueryRow(ctx, `insert into approvals(work_order_id,type,purpose,amount,actor_tg_id,tg_message_id,event_key,raw_text,created_at,details)
 values($1,$2,$3,$4,$5,$6,$7,$8,now(),$9) returning id`, a.OrderID, a.Type, a.Purpose, a.Amount, a.Actor, a.MessageID, a.Event, a.Text, a.Details).Scan(&id)
	return id, err
}

type Limit struct {
	ConsentID int
	Amount    decimal.Decimal
	Unlimited bool
}

func GetLimit(ctx context.Context, q Queryer, order int) (*Limit, error) {
	return One(q.QueryRow(ctx, "select consent_id,amount,unlimited from client_limits where work_order_id=$1", order), func(row Scanner) (Limit, error) {
		var l Limit
		err := row.Scan(&l.ConsentID, &l.Amount, &l.Unlimited)
		return l, err
	})
}

type Method struct {
	ID    string
	Last4 *string
}

func GetMethod(ctx context.Context, q Queryer, client int) (*Method, error) {
	return One(q.QueryRow(ctx, "select payment_method_id,last4 from saved_payment_methods where client_id=$1", client), func(row Scanner) (Method, error) {
		var m Method
		err := row.Scan(&m.ID, &m.Last4)
		return m, err
	})
}

type Operation struct {
	ID, OrderID, ApprovalID, MasterID, PaymentOpID             int
	Purpose, Mode, Status, Key                                 string
	Amount                                                     decimal.Decimal
	Receipt                                                    domain.Receipt
	Result                                                     Object
	PaymentID, InvoiceID, CandidateID, ReceiptStatus, RefundID string
	LimitID                                                    *int
	Created                                                    time.Time
	Reconciled, Reminded, ProviderPaid                         *time.Time
}

const commonOpColumns = "id,work_order_id,approval_id,purpose,status,idempotency_key,amount,receipt,result,coalesce(receipt_status,''),created_at"
const PaymentColumns = commonOpColumns + ",master_approval_id,limit_consent_id,mode,coalesce(payment_id,''),coalesce(invoice_id,''),coalesce(candidate_provider_id,''),reconciled_at,reminded_at,provider_paid_at"
const RefundColumns = commonOpColumns + ",payment_op_id,coalesce(refund_id,'')"

func opTargets(o *Operation) []any {
	return []any{&o.ID, &o.OrderID, &o.ApprovalID, &o.Purpose, &o.Status, &o.Key, &o.Amount, &o.Receipt, &o.Result, &o.ReceiptStatus, &o.Created}
}
func ScanPayment(row Scanner) (Operation, error) {
	var o Operation
	err := row.Scan(append(opTargets(&o), &o.MasterID, &o.LimitID, &o.Mode, &o.PaymentID, &o.InvoiceID, &o.CandidateID, &o.Reconciled, &o.Reminded, &o.ProviderPaid)...)
	return o, err
}
func ScanRefund(row Scanner) (Operation, error) {
	var o Operation
	err := row.Scan(append(opTargets(&o), &o.PaymentOpID, &o.RefundID)...)
	return o, err
}
func GetPayment(ctx context.Context, q Queryer, id int) (*Operation, error) {
	return One(q.QueryRow(ctx, "select "+PaymentColumns+" from payment_ops where id=$1", id), ScanPayment)
}
func ByApproval(ctx context.Context, q Queryer, order int, purpose string, approval int) (*Operation, error) {
	fields, table, scan := OperationTable(purpose)
	return One(q.QueryRow(ctx, "select "+fields+" from "+table+" where work_order_id=$1 and purpose=$2 and approval_id=$3", order, purpose, approval), scan)
}
func OperationTable(purpose string) (string, string, func(Scanner) (Operation, error)) {
	if purpose == domain.Refund {
		return RefundColumns, "refund_ops", ScanRefund
	}
	return PaymentColumns, "payment_ops", ScanPayment
}

func Audit(ctx context.Context, q Queryer, tool string, orderID *int, allowed bool, reason string) error {
	_, err := q.Exec(ctx, "insert into audit_log(work_order_id,tool,allowed,reason,created_at) values($1,$2,$3,$4,now())", orderID, tool, allowed, reason)
	return err
}
func Notify(ctx context.Context, q Queryer, order int, recipient *int64, kind, suffix string, data Object) error {
	if recipient == nil || *recipient == 0 {
		return nil
	}
	_, err := q.Exec(ctx, `insert into notifications(key,work_order_id,recipient,kind,data,created_at,next_attempt_at)
 values(format('%s:%s:%s',$1::int,$3::text,$4::text),$1,$2,$3,$5,now(),now()) on conflict(key) do nothing`, order, *recipient, kind, suffix, data)
	return err
}
