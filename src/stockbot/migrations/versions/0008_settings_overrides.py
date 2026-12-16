"""settings overrides

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-15
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = '0008'
down_revision: str | None = '0007'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table('profile_overrides',
    sa.Column('profile', sa.String(length=32), nullable=False),
    sa.Column('key', sa.String(length=64), nullable=False),
    sa.Column('value', sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), 'postgresql'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('profile', 'key')
    )
    op.create_table('setting_changes',
    sa.Column('id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), autoincrement=True, nullable=False),
    sa.Column('ts', sa.DateTime(timezone=True), nullable=False),
    sa.Column('profile', sa.String(length=32), nullable=False),
    sa.Column('key', sa.String(length=64), nullable=False),
    sa.Column('old_value', sa.Text(), nullable=True),
    sa.Column('new_value', sa.Text(), nullable=True),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_setting_changes_profile'), 'setting_changes', ['profile'], unique=False)
    op.create_index(op.f('ix_setting_changes_ts'), 'setting_changes', ['ts'], unique=False)


def downgrade() -> None:
    op.drop_index(op.f('ix_setting_changes_ts'), table_name='setting_changes')
    op.drop_index(op.f('ix_setting_changes_profile'), table_name='setting_changes')
    op.drop_table('setting_changes')
    op.drop_table('profile_overrides')
