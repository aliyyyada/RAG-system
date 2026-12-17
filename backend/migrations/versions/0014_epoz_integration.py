"""АРМ Договор. Ровно один тип владельца и одноразовые разрешения."""

from alembic import op

revision = "0014"
down_revision = "0013"


def upgrade() -> None:
    op.execute("""ALTER TABLE check_runs ALTER COLUMN user_id DROP NOT NULL,
        ADD package_id bigint, ADD request_key varchar(64) UNIQUE,
        ADD CONSTRAINT ck_check_owner CHECK (
          (user_id IS NOT NULL AND package_id IS NULL AND request_key IS NULL)
          OR (user_id IS NULL AND package_id IS NOT NULL AND package_id > 0 AND session_id IS NULL))""")
    op.execute("ALTER TABLE check_files ADD external_meta jsonb")
    op.execute("""CREATE TABLE check_access (
        digest varchar(64) PRIMARY KEY,
        run_id bigint NOT NULL REFERENCES check_runs(id) ON DELETE CASCADE,
        ticket boolean NOT NULL, expires_at timestamptz NOT NULL)""")
    op.execute("CREATE INDEX ix_check_access_run ON check_access(run_id)")
    op.execute("CREATE TABLE check_rate (bucket text PRIMARY KEY, minute bigint, hits int)")


def downgrade() -> None:
    # Не уничтожаем действующие проверки. Перед откатом дождаться TTL.
    op.execute("ALTER TABLE check_runs ALTER COLUMN user_id SET NOT NULL")
    op.execute("DROP TABLE check_rate, check_access")
    op.execute("ALTER TABLE check_files DROP COLUMN external_meta")
    op.execute(
        "ALTER TABLE check_runs DROP CONSTRAINT ck_check_owner, DROP COLUMN package_id, DROP COLUMN request_key"
    )
