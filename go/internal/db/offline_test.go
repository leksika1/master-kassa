package db_test

import (
	"context"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"github.com/leksika1/master-kassa/go/internal/config"
)

func TestOfflineAlembicPreservesDigestAndTelegramSchema(t *testing.T) {
	dsn := os.Getenv("GO_TEST_DATABASE_URL")
	if dsn == "" {
		t.Skip("GO_TEST_DATABASE_URL is required")
	}
	python := os.Getenv("GO_TEST_PYTHON")
	if python == "" {
		var err error
		python, err = exec.LookPath("python")
		if err != nil {
			t.Fatal("Alembic regression requires Python", err)
		}
	}
	root, err := filepath.Abs("../../..")
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(t.Context(), 45*time.Second)
	defer cancel()
	dbURL, err := url.Parse(config.PostgresURL(dsn))
	if err != nil {
		t.Fatal(err)
	}
	admin, err := pgx.Connect(ctx, dbURL.String())
	if err != nil {
		t.Fatal(err)
	}
	defer admin.Close(context.Background())
	name := "mk_go_offline_" + strings.ReplaceAll(uuid.NewString(), "-", "")
	dbName := pgx.Identifier{name}.Sanitize()
	if _, err = admin.Exec(ctx, "create database "+dbName); err != nil {
		t.Fatal(err)
	}
	defer func() {
		cleanup, stop := context.WithTimeout(context.Background(), 5*time.Second)
		defer stop()
		if _, err := admin.Exec(cleanup, "drop database "+dbName+" with (force)"); err != nil {
			t.Error(err)
		}
	}()
	dbURL.Path = "/" + name
	connection, err := pgx.Connect(ctx, dbURL.String())
	if err != nil {
		t.Fatal(err)
	}
	defer connection.Close(context.Background())
	dbURL.Scheme = "postgresql+asyncpg"
	alembic := func(args ...string) string {
		t.Helper()
		command := exec.CommandContext(ctx, python, append([]string{"-m", "alembic"}, args...)...)
		command.Dir = root
		command.Env = append(os.Environ(), "DATABASE_URL="+dbURL.String(), "PYTHONPATH="+filepath.Join(root, "src"), "PYTHONDONTWRITEBYTECODE=1")
		var stderr strings.Builder
		command.Stderr = &stderr
		out, err := command.Output()
		if err != nil {
			t.Fatalf("alembic %v: %v\n%s", args, err, stderr.String())
		}
		return string(out)
	}
	runSQL := func(sql string) {
		t.Helper()
		if _, err := connection.PgConn().Exec(ctx, sql).ReadAll(); err != nil {
			t.Fatal(err)
		}
	}
	const prior = "20261206_delivery_attempts"
	alembic("upgrade", prior)
	runSQL(`insert into businesses(id,key,name,codifier_file,tax_system_code,default_limit,owner_tg_ids,master_tg_ids)
  values(7,'test','Test service','test.yaml',2,0,'[303]','[]');
  insert into audit_log(tool,allowed,reason,created_at) values
    ('owner_digest_attempt',true,'7:303:2026-12-05',now()),
    ('owner_digest_rejected',false,'7:303:2026-12-05:1796500020',now()),
    ('owner_digest',true,'7:303:2026-02-30',now());`)
	runSQL(alembic("upgrade", prior+":head", "--sql"))
	var tgID, retry int64
	var state, head string
	err = connection.QueryRow(ctx, `select tg_id,state,retry_at from digest_deliveries d join business_participants p
    on p.id=d.participant_id`).Scan(&tgID, &state, &retry)
	if err != nil || tgID != 303 || state != "owner_digest_rejected" || retry != 1796500020 {
		t.Fatalf("digest state after upgrade: %d %s %d %v", tgID, state, retry, err)
	}
	err = connection.QueryRow(ctx, "select version_num from alembic_version").Scan(&head)
	if err != nil || head != "20261206_telegram_updates" {
		t.Fatalf("unexpected Alembic head %q: %v", head, err)
	}
	runSQL("insert into handled_telegram_updates(bot_id,update_id) values(100,101)")
	runSQL(alembic("downgrade", "head:"+prior, "--sql"))
	var absent bool
	err = connection.QueryRow(ctx, `select version_num,to_regclass('handled_telegram_updates') is null from alembic_version`).Scan(&head, &absent)
	if err != nil || head != prior || !absent {
		t.Fatalf("unexpected downgrade: %q %t %v", head, absent, err)
	}
	var count int
	err = connection.QueryRow(ctx, `select count(*) from audit_log where reason='7:303:2026-12-05:1796500020'`).Scan(&count)
	if err != nil || count != 1 {
		t.Fatalf("restored legacy digest count=%d err=%v", count, err)
	}
}
