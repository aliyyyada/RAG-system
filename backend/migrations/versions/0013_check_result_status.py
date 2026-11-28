"""Уточнение применимости и полноты данных в проверках ЕПоЗ."""

from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None

TABLE = "check_results"
CONSTRAINT = "ck_check_results_status"


def upgrade() -> None:
    op.drop_constraint(CONSTRAINT, TABLE, type_="check")
    op.create_check_constraint(
        CONSTRAINT,
        TABLE,
        "status IN ('ok', 'fail', 'warn', 'manual', 'clarify', 'insufficient', 'not_required')",
    )


def downgrade() -> None:
    op.execute(
        "UPDATE check_results SET status = 'manual' "
        "WHERE status IN ('clarify', 'insufficient', 'not_required')"
    )
    op.execute("""
        UPDATE check_results AS result
        SET details = jsonb_set(details, '{items}', updated.items)
        FROM (
            SELECT r.id, jsonb_agg(
                CASE WHEN item->>'status' IN ('clarify', 'insufficient', 'not_required')
                    THEN jsonb_set(item, '{status}', '"manual"'::jsonb)
                    ELSE item END ORDER BY ord
            ) AS items
            FROM check_results AS r
            CROSS JOIN LATERAL jsonb_array_elements(r.details->'items') WITH ORDINALITY AS a(item, ord)
            GROUP BY r.id
            HAVING bool_or(item->>'status' IN ('clarify', 'insufficient', 'not_required'))
        ) AS updated
        WHERE result.id = updated.id
        """)
    op.drop_constraint(CONSTRAINT, TABLE, type_="check")
    op.create_check_constraint(CONSTRAINT, TABLE, "status IN ('ok', 'fail', 'warn', 'manual')")
