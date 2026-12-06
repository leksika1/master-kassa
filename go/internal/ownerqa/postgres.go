package ownerqa

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	storedb "github.com/leksika1/master-kassa/go/internal/db"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
)

// PostgreSQL is satisfied by a pgx pool or connection using the shared Alembic schema.
type PostgreSQL interface {
	Query(context.Context, string, ...any) (pgx.Rows, error)
	QueryRow(context.Context, string, ...any) pgx.Row
	Exec(context.Context, string, ...any) (pgconn.CommandTag, error)
	BeginTx(context.Context, pgx.TxOptions) (pgx.Tx, error)
}

// PostgresStore implements Store over the shared Alembic schema.
type PostgresStore struct {
	db     PostgreSQL
	access bool
}

func NewPostgresStore(db PostgreSQL, access bool) *PostgresStore {
	return &PostgresStore{db: db, access: access}
}

var _ Store = (*PostgresStore)(nil)

type jsonRecord map[string]any

func (r *jsonRecord) UnmarshalJSON(data []byte) error {
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.UseNumber()
	return decoder.Decode((*map[string]any)(r))
}

func collect[T any](ctx context.Context, db PostgreSQL, scan pgx.RowToFunc[T], query string, args ...any) ([]T, error) {
	rows, err := db.Query(ctx, query, args...)
	if err != nil {
		return nil, err
	}
	return pgx.CollectRows(rows, scan)
}

func (s *PostgresStore) Owners(ctx context.Context, businessID int64) ([]int64, error) {
	var owners []int64
	err := s.db.QueryRow(ctx, "SELECT owner_tg_ids FROM businesses WHERE id = $1", businessID).Scan(&owners)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil, nil
	}
	return owners, err
}

func (s *PostgresStore) WorkOrders(ctx context.Context, businessID int64, p Period, status string) ([]OrderRow, error) {
	start, end := p.Bounds()
	return collect(ctx, s.db, pgx.RowToStructByPos[OrderRow], `
		SELECT id, status FROM work_orders
		WHERE business_id = $1 AND created_at >= $2 AND created_at < $3
			AND ($4::text = '' OR status = $4)
		ORDER BY id
	`, businessID, start, end, status)
}

func scanApproval(row pgx.CollectableRow) (Approval, error) {
	var a Approval
	err := row.Scan(&a.ID, &a.OrderID, &a.Type, &a.CreatedAt, (*jsonRecord)(&a.Details))
	return a, err
}

func (s *PostgresStore) ExtraWork(ctx context.Context, businessID int64, outcome string) ([]ExtraLine, []Approval, error) {
	statuses := []string{"declined"}
	types := []string{"client_extra", "client_limit"}
	if outcome == "approved" {
		statuses = []string{"approved", "done"}
		types = append(types, "extra_draft")
	}
	lines, err := collect(ctx, s.db, func(row pgx.CollectableRow) (ExtraLine, error) {
		var line ExtraLine
		a := &line.Linked
		err := row.Scan(&line.ID, &line.Name, &line.UnitPrice, &line.Total,
			&a.ID, &a.OrderID, &a.Type, &a.CreatedAt, (*jsonRecord)(&a.Details))
		return line, err
	}, `
		SELECT l.id, l.name, l.unit_price::text, l.total::text,
			a.id, a.work_order_id, a.type, a.created_at, a.details
		FROM estimate_lines l
		JOIN work_orders o ON o.id = l.work_order_id
		JOIN approvals a ON a.id = l.approval_id AND a.work_order_id = o.id
		WHERE o.business_id = $1 AND l.kind = 'extra' AND l.status = ANY($2::text[])
		ORDER BY l.id
	`, businessID, statuses)
	if err != nil {
		return nil, nil, err
	}
	responses, err := collect(ctx, s.db, scanApproval, `
		SELECT a.id, a.work_order_id, a.type, a.created_at, a.details
		FROM approvals a JOIN work_orders o ON o.id = a.work_order_id
		WHERE o.business_id = $1 AND a.purpose = 'extra' AND a.type = ANY($2::text[])
		ORDER BY a.created_at, a.id
	`, businessID, types)
	return lines, responses, err
}

func (s *PostgresStore) Consents(ctx context.Context, businessID int64, p Period) ([]Approval, error) {
	start, end := p.Bounds()
	return collect(ctx, s.db, scanApproval, `
		SELECT a.id, a.work_order_id, a.type, a.created_at, a.details
		FROM approvals a JOIN work_orders o ON o.id = a.work_order_id
		WHERE o.business_id = $1 AND a.created_at >= $2 AND a.created_at < $3
			AND a.type IN ('master_estimate', 'client_payment', 'client_limit', 'client_extra', 'owner_refund')
		ORDER BY a.created_at, a.id
	`, businessID, start, end)
}

func (s *PostgresStore) DebtSources(ctx context.Context, businessID int64, at time.Time) (DebtSources, error) {
	var sources DebtSources
	var err error
	sources.Completed, err = collect(ctx, s.db, pgx.RowToStructByPos[Completion], `
		SELECT o.id, c.name, l.revision,
			CASE WHEN l.revision = 0 THEN o.diagnostics_done_at ELSE o.done_at END,
			SUM(l.total)::text
		FROM work_orders o JOIN clients c ON c.id = o.client_id
		JOIN estimate_lines l ON l.work_order_id = o.id
		WHERE o.business_id = $1 AND c.business_id = $1 AND l.kind = 'base' AND l.status = 'done'
			AND ((l.revision = 0 AND o.diagnostics_done_at IS NOT NULL)
				OR (l.revision = o.revision AND l.revision > 0 AND o.done_at IS NOT NULL))
		GROUP BY o.id, c.name, l.revision, o.diagnostics_done_at, o.done_at
	`, businessID)
	if err != nil {
		return DebtSources{}, err
	}
	sources.Extras, err = collect(ctx, s.db, func(row pgx.CollectableRow) (ExtraCompletion, error) {
		var e ExtraCompletion
		err := row.Scan(&e.ID, &e.OrderID, &e.Type, &e.CreatedAt, (*jsonRecord)(&e.Details), &e.Client, &e.Amount)
		return e, err
	}, `
		SELECT a.id, a.work_order_id, a.type, a.created_at, a.details, c.name, a.amount::text
		FROM approvals a JOIN work_orders o ON o.id = a.work_order_id
		JOIN clients c ON c.id = o.client_id
		WHERE o.business_id = $1 AND c.business_id = $1 AND a.type = 'extra_completion'
			AND a.purpose = 'extra' AND a.amount IS NOT NULL
		ORDER BY a.created_at, a.id
	`, businessID)
	if err != nil {
		return DebtSources{}, err
	}
	sources.Payments, err = collect(ctx, s.db, func(row pgx.CollectableRow) (PaymentAttempt, error) {
		var p PaymentAttempt
		err := row.Scan(&p.OrderID, &p.Client, &p.Purpose, &p.MasterApprovalID, &p.CreatedAt,
			&p.Amount, &p.Status, (*jsonRecord)(&p.Result))
		return p, err
	}, `
		SELECT p.work_order_id, c.name, p.purpose, p.master_approval_id,
			p.created_at, p.amount::text, p.status, p.result
		FROM payment_ops p JOIN work_orders o ON o.id = p.work_order_id
		JOIN clients c ON c.id = o.client_id
		WHERE o.business_id = $1 AND c.business_id = $1 AND p.created_at <= $2
		ORDER BY p.created_at, p.id
	`, businessID, at)
	return sources, err
}

func (s *PostgresStore) Refunds(ctx context.Context, businessID int64, p Period) ([]RefundRow, error) {
	start, end := p.Bounds()
	return collect(ctx, s.db, func(row pgx.CollectableRow) (RefundRow, error) {
		var r RefundRow
		err := row.Scan(&r.Amount, (*jsonRecord)(&r.Approval), (*jsonRecord)(&r.Result))
		return r, err
	}, `
		SELECT r.amount::text, a.details, r.result
		FROM refund_ops r JOIN work_orders o ON o.id = r.work_order_id
		JOIN approvals a ON a.id = r.approval_id AND a.work_order_id = o.id
		WHERE o.business_id = $1 AND r.status = 'succeeded' AND r.created_at >= $2 AND r.created_at < $3
	`, businessID, start, end)
}

func (s *PostgresStore) Revenue(ctx context.Context, businessID int64, p Period, purpose string, withLines bool) ([]RevenueRow, error) {
	lines, join := "''::text, NULL::text", ""
	if withLines {
		lines = "COALESCE(l.code, ''), l.total::text"
		join = "LEFT JOIN estimate_lines l ON l.work_order_id = o.id AND l.approval_id = p.master_approval_id"
	}
	start, end := p.Bounds()
	return collect(ctx, s.db, pgx.RowToStructByPos[RevenueRow], `
		SELECT p.id, p.amount::text, p.provider_paid_at, o.master_tg_id, `+lines+`
		FROM payment_ops p JOIN work_orders o ON o.id = p.work_order_id `+join+`
		WHERE o.business_id = $1 AND p.status = 'succeeded' AND ($4::text = '' OR p.purpose = $4)
			AND COALESCE(p.provider_paid_at, p.reconciled_at) >= $2
			AND COALESCE(p.provider_paid_at, p.reconciled_at) < $3
		ORDER BY p.id
	`, businessID, start, end, purpose)
}

func (s *PostgresStore) VoiceSamples(ctx context.Context, businessID int64, p Period) ([]VoiceSample, error) {
	start, end := p.Bounds()
	return collect(ctx, s.db, pgx.RowToStructByPos[VoiceSample], `
		SELECT voice_received_at, voice_link_logged_at
		FROM work_orders
		WHERE business_id = $1 AND voice_link_logged_at >= $2 AND voice_link_logged_at < $3
			AND voice_received_at IS NOT NULL AND voice_link_logged_at >= voice_received_at
	`, businessID, start, end)
}

func (s *PostgresStore) Reminders(ctx context.Context, businessID int64, p Period) ([]ReminderRow, error) {
	start, end := p.Bounds()
	return collect(ctx, s.db, pgx.RowToStructByPos[ReminderRow], `
		SELECT n.kind, n.delivered_at
		FROM notifications n JOIN work_orders o ON o.id = n.work_order_id
		WHERE o.business_id = $1 AND n.created_at >= $2 AND n.created_at < $3 AND n.kind IN ('reminder', 'overdue')
	`, businessID, start, end)
}

func (s *PostgresStore) ProviderOrders(ctx context.Context, businessID int64, kind ProviderKind, objectID string) (map[string]int64, error) {
	table, column := "payment_ops", "payment_id"
	switch kind {
	case ProviderPayment:
	case ProviderInvoice:
		column = "invoice_id"
	case ProviderRefund:
		table, column = "refund_ops", "refund_id"
	default:
		return nil, errors.New("unknown provider object kind")
	}
	rows, err := s.db.Query(ctx, `
		SELECT p.`+column+`, p.work_order_id
		FROM `+table+` p JOIN work_orders o ON o.id = p.work_order_id
		WHERE o.business_id = $1 AND p.`+column+` IS NOT NULL AND ($2::text = '' OR p.`+column+` = $2)
	`, businessID, objectID)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	ids := make(map[string]int64)
	for rows.Next() {
		var id string
		var orderID int64
		if err := rows.Scan(&id, &orderID); err != nil {
			return nil, err
		}
		ids[id] = orderID
	}
	return ids, rows.Err()
}

type auditWriter interface {
	Exec(context.Context, string, ...any) (pgconn.CommandTag, error)
}

func insertAudit(ctx context.Context, db auditWriter, e AuditEvent) error {
	_, err := db.Exec(ctx, "INSERT INTO audit_log (tool, allowed, reason, created_at) VALUES ($1, $2, $3, now())",
		e.Tool, e.Allowed, e.Reason)
	return err
}

func (s *PostgresStore) Audit(ctx context.Context, e AuditEvent) error {
	if s.access && (e.Tool == DigestSent || e.Tool == DigestRejectedEvent || e.Tool == DigestUnknown) {
		business, owner, day, retry, err := parseDigestKey(e.Reason)
		if err != nil {
			return err
		}
		return pgx.BeginTxFunc(ctx, s.db, pgx.TxOptions{}, func(tx pgx.Tx) error {
			var member int
			err := tx.QueryRow(ctx, "select id from business_participants where business_id=$1 and tg_id=$2", business, owner).Scan(&member)
			if err != nil {
				return err
			}
			tag, err := tx.Exec(ctx, `update digest_deliveries set state=$3,retry_at=$4
     where participant_id=$1 and day=$2::text::date and state=$5`, member, day, e.Tool, retry, DigestAttempt)
			if err != nil || tag.RowsAffected() == 0 {
				return err
			}
			e.Reason = fmt.Sprintf("participant:%d", member)
			return insertAudit(ctx, tx, e)
		})
	}
	return insertAudit(ctx, s.db, e)
}

type rowQueryer interface {
	QueryRow(context.Context, string, ...any) pgx.Row
}

func latestDigest(ctx context.Context, db rowQueryer, key string) (AuditEvent, error) {
	var e AuditEvent
	err := db.QueryRow(ctx, `
		SELECT tool, allowed, reason FROM audit_log
		WHERE tool IN ($2, $3, $4, $5) AND (reason = $1 OR starts_with(reason, $1 || ':'))
		ORDER BY id DESC LIMIT 1
	`, key, DigestSent, DigestAttempt, DigestRejectedEvent, DigestUnknown).Scan(&e.Tool, &e.Allowed, &e.Reason)
	if errors.Is(err, pgx.ErrNoRows) {
		return AuditEvent{}, nil
	}
	return e, err
}

func (s *PostgresStore) LatestDigest(ctx context.Context, key string) (AuditEvent, error) {
	if s.access {
		return latestAccessDigest(ctx, s.db, key)
	}
	return latestDigest(ctx, s.db, key)
}

func (s *PostgresStore) ReserveDigest(ctx context.Context, businessID, ownerID int64, key string, at time.Time) (bool, error) {
	reserved := false
	err := pgx.BeginTxFunc(ctx, s.db, pgx.TxOptions{IsoLevel: pgx.ReadCommitted}, func(tx pgx.Tx) error {
		var owners []int64
		err := tx.QueryRow(ctx, "SELECT owner_tg_ids FROM businesses WHERE id = $1 FOR UPDATE", businessID).Scan(&owners)
		if errors.Is(err, pgx.ErrNoRows) {
			return nil
		}
		if err != nil || !slices.Contains(owners, ownerID) {
			return err
		}
		var event AuditEvent
		if s.access {
			event, err = latestAccessDigest(ctx, tx, key)
		} else {
			event, err = latestDigest(ctx, tx, key)
		}
		if err != nil {
			return err
		}
		due, err := DigestDue(event, at)
		if err != nil || !due {
			return err
		}
		reason := key
		if s.access {
			_, _, day, _, err := parseDigestKey(key)
			if err != nil {
				return err
			}
			member, err := storedb.ParticipantID(ctx, tx, int(businessID), ownerID)
			if err != nil {
				return err
			}
			if _, err = tx.Exec(ctx, `insert into digest_deliveries(participant_id,day,state) values($1,$2::text::date,$3)
     on conflict(participant_id,day) do update set state=excluded.state,retry_at=null`, member, day, DigestAttempt); err != nil {
				return err
			}
			reason = fmt.Sprintf("participant:%d", member)
		}
		err = insertAudit(ctx, tx, AuditEvent{Tool: DigestAttempt, Allowed: true, Reason: reason})
		reserved = err == nil
		return err
	})
	return reserved && err == nil, err
}
func latestAccessDigest(ctx context.Context, q rowQueryer, key string) (AuditEvent, error) {
	business, owner, day, _, err := parseDigestKey(key)
	if err != nil {
		return AuditEvent{}, err
	}
	var state string
	var retry *int64
	err = q.QueryRow(ctx, `select d.state,d.retry_at from digest_deliveries d
  join business_participants p on p.id=d.participant_id
  where p.business_id=$1 and p.tg_id=$2 and d.day=$3::text::date`, business, owner, day).Scan(&state, &retry)
	if errors.Is(err, pgx.ErrNoRows) {
		return AuditEvent{}, nil
	}
	if err != nil {
		return AuditEvent{}, err
	}
	reason := key
	if retry != nil {
		reason = fmt.Sprintf("%s:%d", key, *retry)
	}
	return AuditEvent{Tool: state, Allowed: state == DigestSent || state == DigestAttempt, Reason: reason}, nil
}
func parseDigestKey(key string) (business, owner int64, day string, retry *int64, err error) {
	parts := strings.Split(key, ":")
	if len(parts) != 3 && len(parts) != 4 {
		err = errors.New("invalid digest key")
		return
	}
	if business, err = strconv.ParseInt(parts[0], 10, 64); err != nil {
		return
	}
	if owner, err = strconv.ParseInt(parts[1], 10, 64); err != nil {
		return
	}
	day = parts[2]
	if _, err = time.Parse(time.DateOnly, day); err != nil {
		return
	}
	if len(parts) == 4 {
		var at int64
		at, err = strconv.ParseInt(parts[3], 10, 64)
		retry = &at
	}
	return
}
