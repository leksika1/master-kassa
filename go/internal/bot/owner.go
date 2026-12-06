package bot

import (
	"context"
	"fmt"
	"slices"
	"strconv"
	"strings"
	"unicode/utf8"

	"github.com/leksika1/master-kassa/go/internal/domain"
	"github.com/leksika1/master-kassa/go/internal/rules"
	"github.com/leksika1/master-kassa/go/internal/services"
)

func (r *Runtime) owner(ctx context.Context, m *Message, command, args string) error {
	business, err := r.Orders.Business(ctx)
	if err != nil {
		return err
	}
	actor, chat := m.From.ID, m.Chat.ID
	if !slices.Contains(business.Owners, actor) {
		if command == "/owner" {
			return services.FlowError("Команда доступна владельцу.")
		}
		return services.FlowError("Сверка доступна владельцу этого сервиса.")
	}
	parts := strings.Fields(args)
	switch command {
	case "/owner":
		var active int
		if err = r.Orders.DB.QueryRow(ctx, "select count(*) from work_orders where business_id=$1 and status<>'closed'", business.ID).Scan(&active); err != nil {
			return err
		}
		return r.say(ctx, chat, fmt.Sprintf("%s\nАктивных заказов: %d", business.Name, active), nil)
	case "/reconcile":
		if len(parts) != 2 || !digits.MatchString(parts[0]) || len(parts[0]) > 10 {
			return services.FlowError("Укажите номер операции из уведомления и ID из ЮKassa после команды /reconcile.")
		}
		id, err := strconv.Atoi(parts[0])
		if err != nil {
			return err
		}
		status, err := r.Poller.Reconcile(ctx, id, actor, parts[1])
		if err != nil {
			return err
		}
		text := map[string]string{
			domain.Succeeded: "Оплата подтверждена ЮKassa.",
			domain.Canceled:  "ЮKassa подтвердила отмену. Клиент может выбрать повторную оплату.",
			domain.Pending:   "Операция сопоставлена. Ожидаем окончательный статус от ЮKassa.",
		}[status]
		if text == "" {
			text = "Исход операции ещё не подтверждён."
		}
		return r.say(ctx, chat, text, nil)
	case "/reconcile_refund":
		const invalid = services.FlowError("Формат: /reconcile_refund номер_платежа ID_возврата 1,2")
		if len(parts) != 3 || utf8.RuneCountInString(parts[1]) > 128 {
			return invalid
		}
		var numbers []int
		for _, raw := range append([]string{parts[0]}, strings.Split(parts[2], ",")...) {
			value, err := strconv.Atoi(raw)
			if err != nil || !digits.MatchString(raw) || len(raw) > 9 {
				return invalid
			}
			numbers = append(numbers, value)
		}
		if len(numbers) < 2 || len(numbers) > 101 {
			return invalid
		}
		indexes := numbers[1:]
		for i := range indexes {
			indexes[i]--
		}
		action := rules.HumanAction{Actor: actor, MessageID: m.ID, Event: strconv.FormatInt(m.ID, 10), Text: m.Text}
		if err := r.Billing.Guard.ReconcileExternalRefund(ctx, business.ID, numbers[0], parts[1], indexes, action); err != nil {
			return err
		}
		return r.say(ctx, chat, "Позиции внешнего возврата записаны. Можно вернуться к претензии.", nil)
	}
	return nil
}
