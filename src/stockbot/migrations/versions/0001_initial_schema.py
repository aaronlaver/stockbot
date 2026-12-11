"""initial schema

Revision ID: 0001
Revises: 
Create Date: 2026-12-11
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = '0001'
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table('articles',
    sa.Column('id', sa.BigInteger(), autoincrement=False, nullable=False),
    sa.Column('source', sa.String(length=64), nullable=False),
    sa.Column('headline', sa.Text(), nullable=False),
    sa.Column('summary', sa.Text(), nullable=False),
    sa.Column('content', sa.Text(), nullable=False),
    sa.Column('url', sa.Text(), nullable=True),
    sa.Column('author', sa.String(length=256), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('ingested_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('raw', sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), 'postgresql'), nullable=False),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_articles_created_at'), 'articles', ['created_at'], unique=False)
    op.create_table('article_symbols',
    sa.Column('article_id', sa.BigInteger(), nullable=False),
    sa.Column('symbol', sa.String(length=16), nullable=False),
    sa.ForeignKeyConstraint(['article_id'], ['articles.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('article_id', 'symbol')
    )
    op.create_index(op.f('ix_article_symbols_symbol'), 'article_symbols', ['symbol'], unique=False)
    op.create_table('forward_returns',
    sa.Column('article_id', sa.BigInteger(), nullable=False),
    sa.Column('symbol', sa.String(length=16), nullable=False),
    sa.Column('horizon', sa.String(length=8), nullable=False),
    sa.Column('status', sa.String(length=16), nullable=False),
    sa.Column('entry_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('entry_price', sa.Float(), nullable=True),
    sa.Column('exit_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('exit_price', sa.Float(), nullable=True),
    sa.Column('ret', sa.Float(), nullable=True),
    sa.Column('bench_ret', sa.Float(), nullable=True),
    sa.Column('excess_ret', sa.Float(), nullable=True),
    sa.Column('computed_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['article_id'], ['articles.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('article_id', 'symbol', 'horizon')
    )
    op.create_index('ix_forward_returns_symbol_horizon', 'forward_returns', ['symbol', 'horizon'], unique=False)
    op.create_table('score_jobs',
    sa.Column('article_id', sa.BigInteger(), nullable=False),
    sa.Column('prompt_version', sa.String(length=32), nullable=False),
    sa.Column('status', sa.String(length=16), nullable=False),
    sa.Column('attempts', sa.Integer(), nullable=False),
    sa.Column('last_error', sa.Text(), nullable=True),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['article_id'], ['articles.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('article_id', 'prompt_version')
    )
    op.create_index(op.f('ix_score_jobs_status'), 'score_jobs', ['status'], unique=False)
    op.create_table('scores',
    sa.Column('id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), autoincrement=True, nullable=False),
    sa.Column('article_id', sa.BigInteger(), nullable=False),
    sa.Column('symbol', sa.String(length=16), nullable=False),
    sa.Column('prompt_version', sa.String(length=32), nullable=False),
    sa.Column('model', sa.String(length=64), nullable=False),
    sa.Column('sentiment', sa.Integer(), nullable=False),
    sa.Column('relevance', sa.String(length=16), nullable=False),
    sa.Column('event_type', sa.String(length=32), nullable=False),
    sa.Column('novelty', sa.String(length=16), nullable=False),
    sa.Column('confidence', sa.Float(), nullable=False),
    sa.Column('rationale', sa.Text(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['article_id'], ['articles.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('article_id', 'symbol', 'prompt_version')
    )
    op.create_index(op.f('ix_scores_article_id'), 'scores', ['article_id'], unique=False)
    op.create_index(op.f('ix_scores_symbol'), 'scores', ['symbol'], unique=False)


def downgrade() -> None:
    op.drop_index(op.f('ix_scores_symbol'), table_name='scores')
    op.drop_index(op.f('ix_scores_article_id'), table_name='scores')
    op.drop_table('scores')
    op.drop_index(op.f('ix_score_jobs_status'), table_name='score_jobs')
    op.drop_table('score_jobs')
    op.drop_index('ix_forward_returns_symbol_horizon', table_name='forward_returns')
    op.drop_table('forward_returns')
    op.drop_index(op.f('ix_article_symbols_symbol'), table_name='article_symbols')
    op.drop_table('article_symbols')
    op.drop_index(op.f('ix_articles_created_at'), table_name='articles')
    op.drop_table('articles')
