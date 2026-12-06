package services

import (
	"context"

	"github.com/jackc/pgx/v5"
	"github.com/leksika1/master-kassa/go/internal/db"
	"github.com/leksika1/master-kassa/go/internal/domain"
	"github.com/leksika1/master-kassa/go/internal/extrawork"
	"github.com/leksika1/master-kassa/go/internal/mcp"
	"github.com/leksika1/master-kassa/go/internal/rules"
)

type ExtraStore struct{ Orders *Orders }

func declinedExtraPayments(ctx context.Context, q db.Queryer, order int) ([]db.Approval, error) {
	rows, err := q.Query(ctx, "select "+db.ApprovalColumns+` from approvals
		where work_order_id=$1 and type=$2 and details->>'state'='payment_declined' order by id`, order, extrawork.DraftType)
	return db.All(rows, err, db.ScanApproval)
}

func (s ExtraStore) InTx(ctx context.Context, work func(extrawork.Tx) error) error {
	return s.Orders.DB.Tx(ctx, func(q pgx.Tx) error { return work(ExtraTx{s.Orders, q}) })
}
func (s ExtraStore) MasterOrders(ctx context.Context, business, actor int64) ([]extrawork.Order, error) {
	if business != int64(s.Orders.BusinessID) {
		return nil, FlowError("Заказ недоступен.")
	}
	rows, err := s.Orders.MasterOrders(ctx, actor)
	out := make([]extrawork.Order, 0, len(rows))
	for _, row := range rows {
		out = append(out, ExtraOrder(row))
	}
	return out, err
}
func (s ExtraStore) RecoverableDrafts(ctx context.Context, business int64) ([]extrawork.DraftRef, error) {
	rows, err := s.Orders.DB.Query(ctx, `select w.id,a.id from approvals a join work_orders w on w.id=a.work_order_id
  where w.business_id=$1 and w.status<>'closed' and a.type='extra_draft' and a.details->>'state'='done'
  and not exists(select 1 from payment_ops p where p.work_order_id=w.id and p.purpose='extra'
   and p.approval_id::text=a.details->>'consent_id'
   and (p.status<>'not_sent' or p.created_at>now()-interval '1 minute')) order by a.id`, business)
	return db.All(rows, err, func(row db.Scanner) (extrawork.DraftRef, error) {
		var ref extrawork.DraftRef
		err := row.Scan(&ref.OrderID, &ref.DraftID)
		return ref, err
	})
}

type ExtraTx struct {
	Orders *Orders
	Query  db.Queryer
}

func ExtraOrder(o db.Order) extrawork.Order {
	return extrawork.Order{ID: int64(o.ID), BusinessID: int64(o.BusinessID), ClientID: int64(o.ClientID),
		MasterTGID: o.Master, Status: o.Status, TaxSystemCode: o.Tax, ClosedAt: o.Closed}
}
func ExtraClient(c db.Client) extrawork.Client {
	out := extrawork.Client{ID: int64(c.ID), Phone: c.Contact.Phone, Email: c.Contact.Email}
	if c.TG != nil {
		out.TGID = *c.TG
	}
	return out
}
func ExtraPayment(p db.Operation) extrawork.Payment {
	out := extrawork.Payment{ID: int64(p.ID), OrderID: int64(p.OrderID), ApprovalID: int64(p.ApprovalID),
		MasterApprovalID: int64(p.MasterID), Purpose: p.Purpose, Mode: p.Mode, Status: p.Status,
		ReceiptStatus: p.ReceiptStatus, CheckoutURL: mcp.CheckoutURL(p.Result), Amount: p.Amount}
	if p.LimitID != nil {
		out.LimitConsentID = int64(*p.LimitID)
	}
	return out
}
func (t ExtraTx) MasterOrder(ctx context.Context, business, id, actor int64) (extrawork.Order, error) {
	if business != int64(t.Orders.BusinessID) {
		return extrawork.Order{}, FlowError("Заказ недоступен.")
	}
	o, err := t.Orders.masterOrder(ctx, t.Query, int(id), actor)
	if err != nil {
		return extrawork.Order{}, err
	}
	return ExtraOrder(*o), nil
}
func (t ExtraTx) ClientOrder(ctx context.Context, business, id, actor int64) (extrawork.Order, extrawork.Client, error) {
	if business != int64(t.Orders.BusinessID) {
		return extrawork.Order{}, extrawork.Client{}, FlowError("Заказ недоступен.")
	}
	o, c, err := t.Orders.clientOrder(ctx, t.Query, int(id), actor)
	if err != nil {
		return extrawork.Order{}, extrawork.Client{}, err
	}
	return ExtraOrder(*o), ExtraClient(c), nil
}
func (t ExtraTx) LockedOrder(ctx context.Context, id int64) (*extrawork.Order, error) {
	o, err := db.LockOrder(ctx, t.Query, int(id))
	if o == nil {
		return nil, err
	}
	out := ExtraOrder(*o)
	return &out, nil
}
func (t ExtraTx) LockClientChat(ctx context.Context, actor int64) error {
	_, err := t.Query.Exec(ctx, "select pg_advisory_xact_lock($1::bigint)", actor)
	return err
}
func (t ExtraTx) Client(ctx context.Context, id int64) (extrawork.Client, error) {
	c, err := db.GetClient(ctx, t.Query, int(id))
	return ExtraClient(c), err
}
func (t ExtraTx) SavedMethod(ctx context.Context, id int64) (*extrawork.SavedMethod, error) {
	return db.One(t.Query.QueryRow(ctx, "select payment_method_id,coalesce(last4,''),coalesce(title,'') from saved_payment_methods where client_id=$1", id),
		func(row db.Scanner) (extrawork.SavedMethod, error) {
			var m extrawork.SavedMethod
			err := row.Scan(&m.ID, &m.Last4, &m.Title)
			return m, err
		})
}
func (t ExtraTx) SaveMethod(ctx context.Context, id int64, m extrawork.SavedMethod) error {
	_, err := t.Query.Exec(ctx, `insert into saved_payment_methods(client_id,payment_method_id,last4,title)
  values($1,$2,nullif($3,''),$4) on conflict(client_id) do update set
  payment_method_id=excluded.payment_method_id,last4=excluded.last4,title=excluded.title`, id, m.ID, m.Last4, m.Title)
	return err
}
func extraApproval(a *db.Approval, err error) (*extrawork.Approval, error) {
	if a == nil {
		return nil, err
	}
	return &extrawork.Approval{ID: int64(a.ID), OrderID: int64(a.OrderID), Actor: a.Actor, MessageID: a.MessageID,
		Type: a.Type, Purpose: a.Purpose, EventKey: a.Event, RawText: a.Text, Amount: a.Amount, CreatedAt: a.Created,
		ValidUntil: a.Expires, Details: extrawork.Details(a.Details)}, err
}
func (t ExtraTx) Approval(ctx context.Context, id int64) (*extrawork.Approval, error) {
	return extraApproval(db.GetApproval(ctx, t.Query, int(id)))
}
func (t ExtraTx) ApprovalForEvent(ctx context.Context, order int64, kind, event string) (*extrawork.Approval, error) {
	return extraApproval(db.EventApproval(ctx, t.Query, int(order), kind, event))
}
func (t ExtraTx) InsertApproval(ctx context.Context, a extrawork.Approval) (int64, error) {
	id, err := db.InsertApproval(ctx, t.Query, db.Approval{OrderID: int(a.OrderID), Type: a.Type, Purpose: a.Purpose, Actor: a.Actor,
		MessageID: a.MessageID, Event: a.EventKey, Text: a.RawText, Amount: a.Amount, Created: a.CreatedAt, Expires: a.ValidUntil, Details: db.Object(a.Details)})
	return int64(id), err
}
func (t ExtraTx) UpdateApprovalDetails(ctx context.Context, id int64, details extrawork.Details) error {
	_, err := t.Query.Exec(ctx, "update approvals set details=$2 where id=$1", id, details)
	return err
}
func (t ExtraTx) OpenRootDrafts(ctx context.Context, order int64) ([]extrawork.Approval, error) {
	rows, err := t.Query.Query(ctx, "select "+db.ApprovalColumns+` from approvals where work_order_id=$1 and type='extra_draft'
  and details->>'state'='draft' and details->>'parent' is null order by id`, order)
	return db.All(rows, err, func(row db.Scanner) (extrawork.Approval, error) {
		a, err := db.ScanApproval(row)
		out, _ := extraApproval(&a, nil)
		return *out, err
	})
}
func (t ExtraTx) ExtraLines(ctx context.Context, order, draft int64) ([]extrawork.Line, error) {
	rows, err := db.Lines(ctx, t.Query, int(order), "kind='extra' and revision=$2", draft)
	lines := make([]extrawork.Line, 0, len(rows))
	for _, l := range rows {
		out := extrawork.Line{ID: int64(l.ID), Code: l.Code, Name: l.Name, Unit: l.Unit, PaymentSubject: l.PaymentSubject,
			Status: l.Status, Quantity: l.Quantity, UnitPrice: l.UnitPrice, Total: l.Total, VATCode: l.VATCode}
		if l.ApprovalID != nil {
			out.ApprovalID = int64(*l.ApprovalID)
		}
		lines = append(lines, out)
	}
	return lines, err
}
func (t ExtraTx) InsertExtraLines(ctx context.Context, order, draft int64, lines []extrawork.Line) error {
	for _, l := range lines {
		_, err := t.Query.Exec(ctx, `insert into estimate_lines(work_order_id,revision,code,name,quantity,unit,unit_price,total,vat_code,payment_subject,kind,status,approval_id)
   values($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,'extra',$11,nullif($12,0))`,
			order, draft, l.Code, l.Name, l.Quantity, l.Unit, l.UnitPrice, l.Total, l.VATCode, l.PaymentSubject, l.Status, l.ApprovalID)
		if err != nil {
			return err
		}
	}
	return nil
}
func (t ExtraTx) UpdateExtraLines(ctx context.Context, lines []extrawork.Line) error {
	for _, l := range lines {
		_, err := t.Query.Exec(ctx, "update estimate_lines set status=$2,approval_id=nullif($3,0) where id=$1", l.ID, l.Status, l.ApprovalID)
		if err != nil {
			return err
		}
	}
	return nil
}
func (t ExtraTx) HasClientReply(ctx context.Context, actor int64, event string) (bool, error) {
	var found bool
	err := t.Query.QueryRow(ctx, `select exists(select 1 from approvals where type='client_extra' and actor_tg_id=$1 and event_key=$2)`, actor, event).Scan(&found)
	return found, err
}
func (s ExtraStore) HasAwaitingOffer(ctx context.Context, business, actor int64) (bool, error) {
	var found bool
	err := s.Orders.DB.QueryRow(ctx, `select exists(select 1 from approvals a join work_orders w on w.id=a.work_order_id
  join clients c on c.id=w.client_id where w.business_id=$1 and w.status<>'closed'
  and c.tg_id=$2 and a.type='extra_draft' and a.details->>'state'='awaiting')`, business, actor).Scan(&found)
	return found, err
}
func (t ExtraTx) UncertainOffer(ctx context.Context, business, actor, order int64, target string) (*extrawork.Notification, error) {
	return db.One(t.Query.QueryRow(ctx, `select n.work_order_id,n.recipient,n.key,n.kind,n.data from notifications n
  join work_orders w on w.id=n.work_order_id where w.business_id=$1 and w.status<>'closed' and n.recipient=$2
  and n.kind='extra_work' and n.work_order_id=$3 and n.delivery_uncertain_at is not null and n.data->>'offer'=$4
  order by n.id desc limit 1`, business, actor, order, target), scanExtraNotification)
}
func (t ExtraTx) DeliveredOffer(ctx context.Context, business, actor, message int64) (*extrawork.Notification, error) {
	return db.One(t.Query.QueryRow(ctx, `select n.work_order_id,n.recipient,n.key,n.kind,n.data from notifications n
  join work_orders w on w.id=n.work_order_id where w.business_id=$1 and w.status<>'closed' and n.recipient=$2
  and n.kind='extra_work' and n.delivered_at is not null and n.data->>'offer' is not null
  and n.data->>'message_id'=$3::bigint::text order by n.id desc limit 1`, business, actor, message), scanExtraNotification)
}
func scanExtraNotification(row db.Scanner) (extrawork.Notification, error) {
	var n extrawork.Notification
	var details db.Object
	err := row.Scan(&n.OrderID, &n.Recipient, &n.Key, &n.Kind, &details)
	n.Data = extrawork.Details(details)
	return n, err
}
func (t ExtraTx) ClientLimit(ctx context.Context, order int64) (*extrawork.ClientLimit, error) {
	l, err := db.GetLimit(ctx, t.Query, int(order))
	if l == nil {
		return nil, err
	}
	return &extrawork.ClientLimit{ConsentID: int64(l.ConsentID), Amount: l.Amount, Unlimited: l.Unlimited}, err
}
func (t ExtraTx) PutClientLimit(ctx context.Context, order int64, l extrawork.ClientLimit) error {
	_, err := t.Query.Exec(ctx, `insert into client_limits(work_order_id,consent_id,amount,unlimited) values($1,$2,$3,$4)
  on conflict(work_order_id) do update set consent_id=excluded.consent_id,amount=excluded.amount,unlimited=excluded.unlimited`,
		order, l.ConsentID, l.Amount, l.Unlimited)
	return err
}
func (t ExtraTx) LimitCommitments(ctx context.Context, order int64) ([]extrawork.Commitment, error) {
	rows, err := t.Query.Query(ctx, `select coalesce((details->>'master_approval_id')::bigint,0),amount,'' as status,true as reservation
  from approvals where work_order_id=$1 and purpose='extra' and type='client_limit' and event_key like 'extra-limit:%'
  and details->>'limit_consent_id' is not null
  union all select master_approval_id,amount,status,false from payment_ops where work_order_id=$1 and purpose='extra'
  and limit_consent_id is not null`, order)
	return db.All(rows, err, func(row db.Scanner) (extrawork.Commitment, error) {
		var c extrawork.Commitment
		err := row.Scan(&c.MasterApprovalID, &c.Amount, &c.Status, &c.Reservation)
		return c, err
	})
}
func (t ExtraTx) Payment(ctx context.Context, id int64) (*extrawork.Payment, error) {
	p, err := db.GetPayment(ctx, t.Query, int(id))
	if p == nil {
		return nil, err
	}
	out := ExtraPayment(*p)
	return &out, nil
}
func (t ExtraTx) PaymentForApproval(ctx context.Context, order int64, purpose string, approval int64) (*extrawork.Payment, error) {
	p, err := db.ByApproval(ctx, t.Query, int(order), purpose, int(approval))
	if p == nil {
		return nil, err
	}
	out := ExtraPayment(*p)
	return &out, nil
}
func (t ExtraTx) HasUnpaidExtra(ctx context.Context, order int64) (bool, error) {
	return hasUnpaidExtra(ctx, t.Query, int(order))
}
func (t ExtraTx) HasActiveExtraPayment(ctx context.Context, order, masterID int64) (bool, error) {
	master := int(masterID)
	return rules.HasActive(ctx, t.Query, int(order), domain.Extra, &master)
}
func (t ExtraTx) Notify(ctx context.Context, n extrawork.Notification) error {
	return db.Enqueue(ctx, t.Query, int(n.OrderID), n.Recipient, n.Key, n.Kind, db.Object(n.Data))
}
func (t ExtraTx) Audit(ctx context.Context, a extrawork.Audit) error {
	order := int(a.OrderID)
	return db.Audit(ctx, t.Query, a.Tool, &order, a.Allowed, a.Reason)
}
