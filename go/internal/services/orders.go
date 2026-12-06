package services

import (
	"context"
	"crypto/rand"
	"encoding/base64"
	"regexp"
	"slices"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/jackc/pgx/v5"
	"github.com/leksika1/master-kassa/go/internal/codifier"
	"github.com/leksika1/master-kassa/go/internal/config"
	"github.com/leksika1/master-kassa/go/internal/db"
	"github.com/leksika1/master-kassa/go/internal/domain"
	"github.com/leksika1/master-kassa/go/internal/llm"
	"github.com/leksika1/master-kassa/go/internal/rules"
	"github.com/shopspring/decimal"
)

type FlowError string

func (e FlowError) Error() string { return string(e) }

var phoneChars = regexp.MustCompile(`^[+0-9() -]+$`)
var nonDigit = regexp.MustCompile(`[^0-9]`)

func DecodeContact(value string) (domain.Contact, error) {
	value = strings.TrimSpace(value)
	var c domain.Contact
	if strings.Contains(value, "@") {
		c.Email = value
	} else {
		if !phoneChars.MatchString(value) {
			return c, FlowError("Введите телефон или email для чека.")
		}
		c.Phone = nonDigit.ReplaceAllString(value, "")
		if len(c.Phone) == 11 && strings.HasPrefix(c.Phone, "8") && !strings.HasPrefix(value, "+") {
			c.Phone = "7" + c.Phone[1:]
		}
	}
	if !c.Valid() {
		return c, FlowError("Введите телефон с кодом страны или корректный email.")
	}
	if utf8.RuneCountInString(value) > 254 {
		return c, FlowError("Контакт слишком длинный.")
	}
	return c, nil
}

type Orders struct {
	DB         *db.Store
	BusinessID int
	Catalog    *codifier.Catalog
	Parser     llm.Parser
}

func Bootstrap(ctx context.Context, store *db.Store, settings config.Settings, c *codifier.Catalog) (int, error) {
	var id int
	owners, masters := settings.Owners, settings.Masters
	if owners == nil {
		owners = []int64{}
	}
	if masters == nil {
		masters = []int64{}
	}
	err := store.QueryRow(ctx, `insert into businesses(key,name,codifier_file,tax_system_code,default_limit,owner_tg_ids,master_tg_ids)
 values($1,$2,$3,$4,$5,$6,$7) on conflict(key) do update set name=excluded.name,codifier_file=excluded.codifier_file,
 tax_system_code=excluded.tax_system_code,default_limit=excluded.default_limit,owner_tg_ids=excluded.owner_tg_ids,
 master_tg_ids=excluded.master_tg_ids returning id`, settings.BusinessKey, c.Business.Name, settings.CodifierPath, c.Business.TaxSystemCode,
		c.Business.DefaultLimit.Decimal, owners, masters).Scan(&id)
	return id, err
}

func (s *Orders) Business(ctx context.Context) (db.Business, error) {
	return db.GetBusiness(ctx, s.DB, s.BusinessID)
}
func (s *Orders) masterOrder(ctx context.Context, q db.Queryer, id int, actor int64) (*db.Order, error) {
	order, err := db.LockOrder(ctx, q, id)
	if err != nil {
		return nil, err
	}
	if order == nil || order.BusinessID != s.BusinessID || order.Master != actor {
		return nil, FlowError("Заказ не найден.")
	}
	business, err := db.GetBusiness(ctx, q, s.BusinessID)
	if err != nil {
		return nil, err
	}
	if !slices.Contains(business.Masters, actor) {
		return nil, FlowError("Действие доступно мастеру.")
	}
	return order, nil
}
func (s *Orders) MasterOrder(ctx context.Context, id int, actor int64) (*db.Order, error) {
	var order *db.Order
	err := s.DB.Tx(ctx, func(tx pgx.Tx) error {
		var err error
		order, err = s.masterOrder(ctx, tx, id, actor)
		return err
	})
	return order, err
}
func (s *Orders) clientOrder(ctx context.Context, q db.Queryer, id int, actor int64) (*db.Order, db.Client, error) {
	order, err := db.LockOrder(ctx, q, id)
	if err != nil {
		return nil, db.Client{}, err
	}
	if order == nil || order.BusinessID != s.BusinessID {
		return nil, db.Client{}, FlowError("Заказ не найден.")
	}
	client, err := db.GetClient(ctx, q, order.ClientID)
	if err != nil {
		return nil, client, err
	}
	if client.TG == nil || *client.TG != actor {
		return nil, client, FlowError("Заказ не найден.")
	}
	return order, client, nil
}
func (s *Orders) CheckClient(ctx context.Context, id int, actor int64) error {
	return s.DB.Tx(ctx, func(q pgx.Tx) error { _, _, err := s.clientOrder(ctx, q, id, actor); return err })
}

func (s *Orders) HasClientOrder(ctx context.Context, actor int64) (bool, error) {
	var found bool
	err := s.DB.QueryRow(ctx, `select exists(select 1 from clients c join work_orders w on w.client_id=c.id
		where w.business_id=$1 and c.tg_id=$2)`, s.BusinessID, actor).Scan(&found)
	return found, err
}

func (s *Orders) Create(ctx context.Context, actor int64, name, contact, asset string) (db.Order, error) {
	name, asset = strings.TrimSpace(name), strings.TrimSpace(asset)
	if name == "" || asset == "" || utf8.RuneCountInString(name) > 128 || utf8.RuneCountInString(asset) > 500 {
		return db.Order{}, FlowError("Введите имя клиента и описание в допустимой длине.")
	}
	c, err := DecodeContact(contact)
	if err != nil {
		return db.Order{}, err
	}
	lines, err := s.Catalog.Estimate([]domain.Request{{Code: s.Catalog.Diagnostics.Code, Quantity: decimal.NewFromInt(1)}})
	if err != nil {
		return db.Order{}, FlowError(err.Error())
	}
	raw := make([]byte, 24)
	if _, err := rand.Read(raw); err != nil {
		return db.Order{}, err
	}
	token := base64.RawURLEncoding.EncodeToString(raw)
	var order db.Order
	err = s.DB.Tx(ctx, func(q pgx.Tx) error {
		business, err := db.GetBusiness(ctx, q, s.BusinessID)
		if err != nil {
			return err
		}
		if !slices.Contains(business.Masters, actor) {
			return FlowError("Создать заказ может мастер.")
		}
		var clientID, assetID int
		if err = q.QueryRow(ctx, `insert into clients(business_id,name,phone,email) values($1,$2,nullif($3,''),nullif($4,'')) returning id`,
			s.BusinessID, name, c.Phone, c.Email).Scan(&clientID); err != nil {
			return err
		}
		if err = q.QueryRow(ctx, "insert into assets(client_id,description) values($1,$2) returning id", clientID, asset).Scan(&assetID); err != nil {
			return err
		}
		order, err = db.ScanOrder(q.QueryRow(ctx, `insert into work_orders(business_id,client_id,asset_id,master_tg_id,order_token,status,tax_system_code,revision,draft_has_unmatched,created_at)
   values($1,$2,$3,$4,$5,'accepted',$6,0,false,now()) returning `+db.OrderColumns, s.BusinessID, clientID, assetID, actor, token, business.Tax))
		if err != nil {
			return err
		}
		return db.InsertLine(ctx, q, order.ID, 0, lines[0])
	})
	return order, err
}

func (s *Orders) Bind(ctx context.Context, token string, actor int64) (*db.Order, decimal.Decimal, error) {
	var order *db.Order
	amount := decimal.Zero
	err := s.DB.Tx(ctx, func(q pgx.Tx) error {
		var err error
		order, err = db.One(q.QueryRow(ctx, "select "+db.OrderColumns+" from work_orders where business_id=$1 and order_token=$2 for update", s.BusinessID, token), db.ScanOrder)
		if err != nil {
			return err
		}
		invalid := FlowError("Ссылка на заказ недействительна.")
		if order == nil || order.Status == domain.Closed || order.Master == actor {
			return invalid
		}
		client, err := db.GetClient(ctx, q, order.ClientID)
		if err != nil {
			return err
		}
		if client.TG != nil && *client.TG != actor {
			return invalid
		}
		if _, err = q.Exec(ctx, "update clients set tg_id=$2 where id=$1", client.ID, actor); err != nil {
			return err
		}
		diagnostic, err := DiagnosticLine(ctx, q, order.ID)
		if err == nil {
			amount = diagnostic.Total
		}
		return err
	})
	return order, amount, err
}

func DiagnosticLine(ctx context.Context, q db.Queryer, order int) (db.EstimateLine, error) {
	lines, err := db.Lines(ctx, q, order, "kind='base' and revision=0")
	if err != nil {
		return db.EstimateLine{}, err
	}
	if len(lines) != 1 {
		return db.EstimateLine{}, FlowError("У заказа нет позиции диагностики.")
	}
	return lines[0], nil
}

func BaseLines(ctx context.Context, q db.Queryer, order *db.Order) ([]db.EstimateLine, error) {
	return db.Lines(ctx, q, order.ID, "revision=$2 and revision>0 and kind='base' and status in ('approved','done')", order.Revision)
}

type Draft struct {
	Revision  int
	Lines     []domain.Line
	Unmatched []string
}

const cannotEdit = FlowError("Смету можно подготовить после оплаты диагностики и до её подтверждения.")

func (s *Orders) ProposeTranscript(ctx context.Context, id int, actor int64, transcript string, voiceAt *time.Time) (Draft, error) {
	order, err := s.MasterOrder(ctx, id, actor)
	if err != nil {
		return Draft{}, err
	}
	if order.Status != domain.DiagnosticsPaid {
		return Draft{}, cannotEdit
	}
	parsed, err := s.Parser.Parse(ctx, transcript, s.Catalog)
	if err != nil {
		return Draft{}, err
	}
	return s.Propose(ctx, id, actor, parsed.Requests, parsed.Unmatched, voiceAt, &order.Revision)
}

func (s *Orders) Propose(ctx context.Context, id int, actor int64, items []domain.Request, unmatched []string, voiceAt *time.Time, revision *int) (Draft, error) {
	draft := Draft{Unmatched: unmatched}
	for _, item := range items {
		if item.Code == s.Catalog.Diagnostics.Code {
			return Draft{}, FlowError("Диагностика оплачивается отдельно и в смету ремонта не входит.")
		}
	}
	if len(items) > 0 {
		var err error
		draft.Lines, err = s.Catalog.Estimate(items)
		if err != nil {
			return Draft{}, FlowError(err.Error())
		}
	}
	if len(draft.Lines) == 0 && len(unmatched) == 0 {
		return Draft{}, FlowError("Добавьте хотя бы одну позицию в смету.")
	}
	err := s.DB.Tx(ctx, func(q pgx.Tx) error {
		order, err := s.masterOrder(ctx, q, id, actor)
		if err != nil {
			return err
		}
		if order.Status != domain.DiagnosticsPaid {
			return cannotEdit
		}
		if revision != nil && *revision != order.Revision {
			return FlowError("Смета уже обновилась. Откройте последнюю версию.")
		}
		if _, err = q.Exec(ctx, `update estimate_lines set status='declined' where work_order_id=$1 and revision>0 and kind='base' and status='proposed'`, id); err != nil {
			return err
		}
		if err = q.QueryRow(ctx, `update work_orders set revision=revision+1,draft_has_unmatched=$2,voice_received_at=coalesce($3,voice_received_at)
   where id=$1 returning revision`, id, len(unmatched) > 0, voiceAt).Scan(&draft.Revision); err != nil {
			return err
		}
		for _, line := range draft.Lines {
			if err := db.InsertLine(ctx, q, id, draft.Revision, line); err != nil {
				return err
			}
		}
		return nil
	})
	return draft, err
}

func (s *Orders) Confirm(ctx context.Context, id, revision int, action rules.HumanAction) error {
	return s.DB.Tx(ctx, func(q pgx.Tx) error {
		order, err := s.masterOrder(ctx, q, id, action.Actor)
		if err != nil {
			return err
		}
		if order.Status == domain.EstimateConfirmed && order.Revision == revision {
			return nil
		}
		if order.Status != domain.DiagnosticsPaid {
			return cannotEdit
		}
		if order.Revision != revision || order.Unmatched || revision == 0 {
			return FlowError("Обновите смету и уточните все нераспознанные позиции.")
		}
		rows, err := db.Lines(ctx, q, id, "revision=$2 and kind='base' and status='proposed'", revision)
		if err != nil {
			return err
		}
		if len(rows) == 0 {
			return FlowError("Добавьте позиции в смету.")
		}
		lines := db.Snapshots(rows)
		if err := s.Catalog.CheckDraftQuantities(lines); err != nil {
			return FlowError(err.Error())
		}
		amount := domain.Total(lines)
		approval, err := insertAction(ctx, q, id, action, domain.MasterEstimate, domain.Final, &amount, nil)
		if err != nil {
			return err
		}
		if _, err = q.Exec(ctx, `update estimate_lines set status='approved',approval_id=$3
   where work_order_id=$1 and revision=$2 and kind='base' and status='proposed'`, id, revision, approval); err != nil {
			return err
		}
		_, err = q.Exec(ctx, "update work_orders set status='estimate_confirmed' where id=$1", id)
		return err
	})
}

func insertAction(ctx context.Context, q db.Queryer, id int, action rules.HumanAction, kind, purpose string, amount *decimal.Decimal, details db.Object) (int, error) {
	approval, err := rules.Approval(id, action, kind, purpose, amount, details)
	if err != nil {
		return 0, err
	}
	return db.InsertApproval(ctx, q, approval)
}

func (s *Orders) Begin(ctx context.Context, id int, actor int64) error {
	return s.DB.Tx(ctx, func(q pgx.Tx) error {
		order, err := s.masterOrder(ctx, q, id, actor)
		if err != nil {
			return err
		}
		if order.Status == domain.InProgress {
			return nil
		}
		if order.Status != domain.EstimateConfirmed {
			return FlowError("Сначала подтвердите смету.")
		}
		_, err = q.Exec(ctx, "update work_orders set status='in_progress' where id=$1", id)
		return err
	})
}

func (s *Orders) Close(ctx context.Context, id int, actor int64) error {
	return s.DB.Tx(ctx, func(q pgx.Tx) error {
		order, err := s.masterOrder(ctx, q, id, actor)
		if err != nil {
			return err
		}
		if order.Status != domain.Paid {
			return FlowError("Заказ можно закрыть после оплаты.")
		}
		unpaid, err := hasUnpaidExtra(ctx, q, id)
		if err != nil {
			return err
		}
		if unpaid {
			return FlowError("Заказ можно закрыть после оплаты согласованных допработ.")
		}
		if _, err = q.Exec(ctx, "update work_orders set status='closed',closed_at=now() where id=$1", id); err != nil {
			return err
		}
		_, err = q.Exec(ctx, "update approvals set valid_until=now() where work_order_id=$1 and (valid_until is null or valid_until>now())", id)
		return err
	})
}
func hasUnpaidExtra(ctx context.Context, q db.Queryer, id int) (bool, error) {
	var unpaid bool
	err := q.QueryRow(ctx, `select exists(select 1 from estimate_lines l
  where l.work_order_id=$1 and l.kind='extra' and l.status in ('approved','done') and not exists(
  select 1 from payment_ops p where p.work_order_id=$1 and p.purpose='extra' and p.status='succeeded' and p.master_approval_id=l.approval_id))`, id).Scan(&unpaid)
	return unpaid, err
}
func (s *Orders) MasterOrders(ctx context.Context, actor int64) ([]db.Order, error) {
	rows, err := s.DB.Query(ctx, "select "+db.OrderColumns+" from work_orders where business_id=$1 and master_tg_id=$2 and status<>'closed' order by id desc limit 30", s.BusinessID, actor)
	return db.All(rows, err, db.ScanOrder)
}
