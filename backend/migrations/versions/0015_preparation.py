"""Подготовка пакета. Снимок хранится в существующем check_runs.params JSONB."""

from alembic import op

revision = "0015"
down_revision = "0014"


def _constraint(states):
    op.drop_constraint("ck_check_runs_status", "check_runs", type_="check")
    op.create_check_constraint("ck_check_runs_status", "check_runs", f"status IN ({states})")


BASE = "'queued','running','done','error','cancelled'"


def upgrade():
    _constraint(BASE + ",'preparing'")


def downgrade():
    # Существующие черновики не переводим в очередь старой версии.
    _constraint(BASE)
