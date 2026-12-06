package bot

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"strconv"
	"time"
	"unicode/utf8"

	"github.com/jackc/pgx/v5"
	"github.com/leksika1/master-kassa/go/internal/db"
	"github.com/leksika1/master-kassa/go/internal/domain"
	"github.com/leksika1/master-kassa/go/internal/mcp"
	"github.com/shopspring/decimal"
)

type Delivery struct {
	DB         *db.Store
	API        *API
	BusinessID int
	Fake       bool
}
type notification struct {
	ID, Order int
	Recipient int64
	Kind      string
	Data      db.Object
}

func scanNotification(row db.Scanner) (notification, error) {
	var n notification
	err := row.Scan(&n.ID, &n.Order, &n.Recipient, &n.Kind, &n.Data)
	return n, err
}
func (d *Delivery) Run(ctx context.Context) {
	for ctx.Err() == nil {
		if err := d.Tick(ctx); err != nil && ctx.Err() == nil {
			slog.Warn("delivery_iteration_failed", "type", fmt.Sprintf("%T", err))
		}
		timer := time.NewTimer(time.Second)
		select {
		case <-ctx.Done():
			timer.Stop()
			return
		case <-timer.C:
		}
	}
}
func (d *Delivery) Tick(ctx context.Context) error {
	for range 50 {
		var n *notification
		skipped := false
		err := d.DB.Tx(ctx, func(q pgx.Tx) error {
			var err error
			n, err = db.One(q.QueryRow(ctx, `select n.id,n.work_order_id,n.recipient,n.kind,n.data from notifications n
    join work_orders w on w.id=n.work_order_id
    where n.delivered_at is null and n.next_attempt_at<=now() and w.business_id=$1
    order by n.id limit 1 for update of n skip locked`, d.BusinessID), scanNotification)
			if err != nil || n == nil {
				return err
			}
			expected := ""
			switch n.Kind {
			case "checkout", "reminder":
				expected = domain.Pending
			case "owner_reconciliation":
				expected = domain.Unknown
			}
			if expected != "" {
				id, _ := domain.Int(n.Data["operation_id"])
				op, err := db.GetPayment(ctx, q, id)
				if err != nil {
					return err
				}
				if op == nil || op.Status != expected {
					skipped = true
					_, err = q.Exec(ctx, "update notifications set delivered_at=now() where id=$1", n.ID)
					return err
				}
			}
			_, err = q.Exec(ctx, "update notifications set next_attempt_at=now()+interval '2 minutes' where id=$1", n.ID)
			return err
		})
		if err != nil || n == nil {
			return err
		}
		if skipped {
			continue
		}
		if err = d.send(ctx, *n); err != nil {
			slog.Warn("notification_failed", "id", n.ID, "type", fmt.Sprintf("%T", err))
			var limited RetryAfter
			if errors.As(err, &limited) {
				if _, err = d.DB.Exec(ctx, "update notifications set next_attempt_at=$2 where id=$1", n.ID, time.Now().Add(time.Duration(limited))); err != nil {
					return err
				}
			}
			continue
		}
		if err = d.markDelivered(ctx, *n); err != nil {
			return err
		}
	}
	return nil
}
func (d *Delivery) send(ctx context.Context, n notification) error {
	text, markup, err := render(n, d.Fake)
	if err != nil {
		return err
	}
	if n.Kind == "paid_client" {
		rows, ok := n.Data["items"].([]any)
		if !ok {
			return mcp.ErrResponse
		}
		for _, value := range rows {
			row, ok := value.(map[string]any)
			if !ok {
				return mcp.ErrResponse
			}
			count, ok := domain.Int(row["quantity"])
			amount, err := domain.Decimal(row["price"])
			if !ok || err != nil {
				return mcp.ErrResponse
			}
			line := fmt.Sprintf("%s × %d · %s", mcp.Text(row, "description"), count, money(amount.Mul(decimal.NewFromInt(int64(count)))))
			if utf8.RuneCountInString(text)+utf8.RuneCountInString(line) >= 3700 {
				if _, err = d.API.Send(ctx, n.Recipient, text, nil); err != nil {
					return err
				}
				text = "Позиции чека"
			}
			text += "\n" + line
		}
	}
	_, err = d.API.Send(ctx, n.Recipient, text, markup)
	return err
}
func (d *Delivery) markDelivered(ctx context.Context, n notification) error {
	var elapsed *float64
	err := d.DB.Tx(ctx, func(q pgx.Tx) error {
		var at time.Time
		if err := q.QueryRow(ctx, "update notifications set delivered_at=now() where id=$1 returning delivered_at", n.ID).Scan(&at); err != nil {
			return err
		}
		if n.Kind != "checkout" || n.Data["purpose"] != domain.Final {
			return nil
		}
		var started time.Time
		err := q.QueryRow(ctx, `update work_orders set voice_link_logged_at=$2 where id=$1 and voice_received_at is not null
   and voice_link_logged_at is null returning voice_received_at`, n.Order, at).Scan(&started)
		if errors.Is(err, pgx.ErrNoRows) {
			return nil
		}
		if err == nil {
			seconds := at.Sub(started).Seconds()
			elapsed = &seconds
		}
		return err
	})
	if err == nil && elapsed != nil {
		slog.Info("voice_to_payment_link_seconds", "seconds", *elapsed, "order_id", n.Order)
	}
	return err
}

var purposes = map[string]string{domain.Diagnostics: "диагностика", domain.Final: "ремонт", domain.Extra: "допработы"}

func render(n notification, fake bool) (string, any, error) {
	data, order := n.Data, n.Order
	purpose := mcp.Text(data, "purpose")
	subject := purposes[purpose]
	if subject == "" {
		subject = "заказ"
	}
	price := ""
	if raw, ok := data["amount"]; ok {
		amount, err := domain.Decimal(raw)
		if err != nil {
			return "", nil, err
		}
		price = money(amount)
	}
	operation, _ := domain.Int(data["operation_id"])
	opID := strconv.Itoa(operation)
	var text string
	var markup any
	switch n.Kind {
	case "checkout", "reminder":
		text = fmt.Sprintf("К оплате за %s %s", subject, price)
		if n.Kind == "reminder" {
			text = "Ссылка на оплату ещё действует"
		}
		var rows [][]Button
		if fake {
			text += "\nДемонстрационный платёж."
			rows = append(rows, []Button{button("Оплатить в демо", "fake", order, opID)})
		} else {
			text += "\n" + mcp.Text(data, "url")
		}
		if n.Kind == "checkout" && purpose == domain.Diagnostics {
			version, _ := domain.Int(data["limit_version"])
			text += "\nЛимит ниже разрешает оплату выполненных допработ с сохранённой карты."
			rows = append(rows, limitKeyboard(order, version).Rows...)
		}
		if len(rows) > 0 {
			markup = keyboard(rows...)
		}
	case "diagnostics_offer":
		text = "Диагностика готова. " + fmt.Sprintf(startConsent, price)
		markup = one(acceptCheckout, "join", order, "")
	case "final_offer":
		text = "Итого " + price + ". "
		var rows [][]Button
		if card := mcp.Text(data, "card"); card != "" {
			if last4 := mcp.Text(data, "last4"); last4 != "" {
				text += "Списать с карты *" + last4 + "?"
			} else {
				text += "Списать сохранённым способом оплаты?"
			}
			rows = append(rows, []Button{button("Подтвердить списание", "card", order, card)})
		}
		rows = append(rows, []Button{button("Получить счёт", "invoice", order, "")})
		markup = keyboard(rows...)
	case "payment_failed_client":
		text = fmt.Sprintf("Оплата за %s на %s отменена. Выберите способ повторной оплаты.", subject, price)
		if purpose == domain.Diagnostics {
			markup = one("Новая ссылка", "retrylink", order, opID)
		} else {
			var rows [][]Button
			if card := mcp.Text(data, "card"); card != "" {
				label := "Повторить сохранённым способом"
				if last4 := mcp.Text(data, "last4"); last4 != "" {
					label = "Повторить с карты *" + last4
				}
				rows = append(rows, []Button{button(label, "retrycard", order, opID+"."+card)})
			}
			rows = append(rows, []Button{button("Новый счёт", "retryinv", order, opID)})
			markup = keyboard(rows...)
		}
	case "paid_master", "paid_client":
		text = fmt.Sprintf("Оплачено %s (%s). Чек зарегистрирован.", price, subject)
		if n.Kind == "paid_client" {
			text += fiscalText(data["fiscal"])
		} else if purpose == domain.Diagnostics {
			markup = one("Подготовить смету", "draft", order, "")
		} else if purpose == domain.Final {
			markup = one("Закрыть заказ", "close", order, "")
		}
	case "receipt_failed":
		text = fmt.Sprintf("Оплата подтверждена (%s, %s). ЮKassa сообщила об ошибке регистрации чека.", subject, price)
	case "receipt_failed_client":
		text = "Оплата получена. При регистрации чека произошла ошибка, мастер уведомлён."
	case "payment_failed_master":
		text = fmt.Sprintf("Оплата отменена (%s). Клиент получил варианты повторной оплаты.", subject)
	case "provider_unknown":
		text = fmt.Sprintf("Нужно сверить результат в ЮKassa (%s). Код операции %s.", subject, mcp.Text(data, "operation_key"))
	case "owner_reconciliation":
		kind := "платежа"
		if data["mode"] == "invoice" {
			kind = "счёта"
		}
		text = fmt.Sprintf("ЮKassa ещё не подтвердила исход (%s, %s). Найдите ID %s по коду %s в ЮKassa. Затем отправьте /reconcile %s ID",
			subject, price, kind, mcp.Text(data, "operation_key"), opID)
	case "overdue":
		text = fmt.Sprintf("Клиент ещё не оплатил (%s).", subject)
	case "external_refund_review":
		text = fmt.Sprintf("Не удалось определить позиции внешнего возврата по платежу №%v. Проверьте возврат в ЮKassa и укажите номера позиций исходного чека, начиная с 1:\n/reconcile_refund %v %s 1,2 (замените 1,2 фактическими номерами). До сверки новые возвраты заблокированы.",
			data["payment_op_id"], data["payment_op_id"], mcp.Text(data, "refund_id"))
	case "refund_status":
		status := "отменён"
		if data["status"] == domain.Succeeded {
			status = "выполнен"
		}
		text = claimPrefix(data) + fmt.Sprintf("Возврат %s %s.", price, status) + fiscalText(data["fiscal"])
		if message := mcp.Text(data, "message"); message != "" && data["status"] == domain.Succeeded {
			text += "\n" + message
		}
	case "refund_manual":
		text = claimPrefix(data) + fmt.Sprintf("Проверьте возврат %s вручную в ЮKassa. Код операции %s.", price, mcp.Text(data, "operation_key"))
	case "refund_receipt":
		text = "ЮKassa сообщила об ошибке регистрации чека возврата."
		if data["status"] == domain.Succeeded {
			text = "Чек возврата зарегистрирован."
		}
		text = claimPrefix(data) + text + fiscalText(data["fiscal"])
	default:
		return "", nil, errors.New("unknown notification kind")
	}
	return fmt.Sprintf("Заказ №%d. %s", order, text), markup, nil
}
func fiscalText(value any) string {
	if value == nil || value == "" || value == false {
		return ""
	}
	if id, ok := domain.Int(value); ok && id == 0 {
		return ""
	}
	return fmt.Sprintf(" Фискальный документ №%v.", value)
}
func claimPrefix(data db.Object) string {
	if id, ok := domain.Int(data["claim_id"]); ok && id != 0 {
		return fmt.Sprintf("Претензия №%d. ", id)
	}
	return ""
}
