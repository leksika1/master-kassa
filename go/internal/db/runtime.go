package db

import (
	"context"
	"errors"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"
)

// RuntimeLock uses the same database lock as the Python bot.
func (s *Store) RuntimeLock(ctx context.Context) (*pgxpool.Conn, error) {
	conn, err := s.Acquire(ctx)
	if err != nil {
		return nil, err
	}
	var acquired bool
	err = conn.QueryRow(ctx, "select pg_try_advisory_lock($1::bigint)", int64(0x4D41535445524B41)).Scan(&acquired)
	if err != nil || !acquired {
		conn.Release()
		if err != nil {
			return nil, err
		}
		return nil, errors.New("Бот уже запущен для этой базы PostgreSQL.")
	}
	return conn, nil
}
func WatchRuntimeLock(ctx context.Context, conn *pgxpool.Conn) error {
	ticker := time.NewTicker(2 * time.Second)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-ticker.C:
			check, cancel := context.WithTimeout(ctx, 5*time.Second)
			err := conn.Conn().Ping(check)
			cancel()
			if err != nil {
				return err
			}
		}
	}
}
func AccessSchema(ctx context.Context, q Queryer) (bool, error) {
	var available bool
	err := q.QueryRow(ctx, "select to_regclass('business_participants') is not null").Scan(&available)
	return available, err
}
func ParticipantID(ctx context.Context, q Queryer, business int, actor int64) (int, error) {
	_, err := q.Exec(ctx, `insert into business_participants(business_id,tg_id) values($1,$2)
  on conflict(business_id,tg_id) do nothing`, business, actor)
	if err != nil {
		return 0, err
	}
	var participant int
	err = q.QueryRow(ctx, "select id from business_participants where business_id=$1 and tg_id=$2", business, actor).Scan(&participant)
	return participant, err
}
