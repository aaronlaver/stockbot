"""profiles: tag decisions, agent runs, and LLM spend by profile; earnings calendar

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-11
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

JSONType = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")
BigIntPK = sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def upgrade() -> None:
    with op.batch_alter_table("decisions") as b:
        b.add_column(sa.Column("profile", sa.String(32), nullable=False, server_default="claude"))
        b.add_column(sa.Column("ref_price", sa.Float(), nullable=True))
        b.add_column(sa.Column("ref_spy_price", sa.Float(), nullable=True))
        b.create_index("ix_decisions_profile", ["profile"])

    with op.batch_alter_table("llm_usage") as b:
        b.add_column(sa.Column("profile", sa.String(32), nullable=True))
        b.create_index("ix_llm_usage_profile", ["profile"])

    # agent_runs gets a profile column and a new unique key. Rebuilt rather than altered so the
    # same steps work on Postgres and SQLite (whose original constraint has no name to drop).
    op.create_table(
        "agent_runs_new",
        sa.Column("id", BigIntPK, autoincrement=True, nullable=False),
        sa.Column("profile", sa.String(32), nullable=False, server_default="claude"),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("slot", sa.String(32), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("detail", JSONType, nullable=True),
        sa.Column("model", sa.String(64), nullable=True),
        sa.Column("cost_usd", sa.Float(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("profile", "kind", "slot", name="uq_agent_runs_profile_kind_slot"),
    )
    op.execute(
        "INSERT INTO agent_runs_new (id, profile, kind, slot, started_at, status, summary, detail, model, cost_usd) "
        "SELECT id, 'claude', kind, slot, started_at, status, summary, detail, model, cost_usd FROM agent_runs"
    )
    op.drop_index("ix_agent_runs_started_at", table_name="agent_runs")
    op.drop_table("agent_runs")
    op.rename_table("agent_runs_new", "agent_runs")
    op.create_index("ix_agent_runs_started_at", "agent_runs", ["started_at"])
    op.create_index("ix_agent_runs_profile", "agent_runs", ["profile"])
    if op.get_bind().dialect.name == "postgresql":
        op.execute(
            "SELECT setval(pg_get_serial_sequence('agent_runs', 'id'), COALESCE((SELECT MAX(id) FROM agent_runs), 0) + 1, false)"
        )

    op.create_table(
        "earnings_calendar",
        sa.Column("symbol", sa.String(16), nullable=False),
        sa.Column("report_date", sa.Date(), nullable=False),
        sa.Column("fiscal_date_ending", sa.Date(), nullable=True),
        sa.Column("eps_estimate", sa.Float(), nullable=True),
        sa.Column("time_of_day", sa.String(16), nullable=True),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("symbol", "report_date"),
    )


def downgrade() -> None:
    op.drop_table("earnings_calendar")
    op.drop_index("ix_agent_runs_profile", table_name="agent_runs")
    with op.batch_alter_table("llm_usage") as b:
        b.drop_index("ix_llm_usage_profile")
        b.drop_column("profile")
    with op.batch_alter_table("decisions") as b:
        b.drop_index("ix_decisions_profile")
        b.drop_column("ref_spy_price")
        b.drop_column("ref_price")
        b.drop_column("profile")
