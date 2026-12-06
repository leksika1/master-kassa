package db

import (
	"context"

	"github.com/jackc/pgx/v5"
)

// TelegramUpdates retains completed updates until Telegram confirms their offset.
type TelegramUpdates struct {
	DB    *Store
	BotID int64
}

func (s TelegramUpdates) Receive(ctx context.Context, acknowledged int64, ids []int64) ([]int64, error) {
	var handled []int64
	if acknowledged == 0 && len(ids) == 0 {
		return nil, nil
	}
	err := s.DB.Tx(ctx, func(tx pgx.Tx) error {
		if acknowledged > 0 {
			if _, err := tx.Exec(ctx, "delete from handled_telegram_updates where bot_id=$1 and update_id<$2", s.BotID, acknowledged); err != nil {
				return err
			}
		}
		if len(ids) == 0 {
			return nil
		}
		rows, err := tx.Query(ctx, "select update_id from handled_telegram_updates where bot_id=$1 and update_id=any($2)", s.BotID, ids)
		if err != nil {
			return err
		}
		handled, err = pgx.CollectRows(rows, pgx.RowTo[int64])
		return err
	})
	return handled, err
}
func (s TelegramUpdates) Record(ctx context.Context, id int64) error {
	_, err := s.DB.Exec(ctx, "insert into handled_telegram_updates(bot_id,update_id) values($1,$2) on conflict do nothing", s.BotID, id)
	return err
}
