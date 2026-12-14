"""Persist immutable daily plan history and enforce one active revision per date."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = '0011_daily_plans'
down_revision = '0010_scheduling'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'daily_plans',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('local_date', sa.Date(), nullable=False),
        sa.Column('timezone', sa.String(255), nullable=False),
        sa.Column('revision', sa.Integer(), nullable=False),
        sa.Column('version', sa.Integer(), server_default=sa.text('1'), nullable=False),
        sa.Column('status', sa.String(16), server_default=sa.text("'draft'"), nullable=False),
        sa.Column('base_active_revision', sa.Integer()),
        sa.Column('captured_context', postgresql.JSONB(), nullable=False),
        sa.Column('content', postgresql.JSONB(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('approved_at', sa.DateTime(timezone=True)),
        sa.Column('closed_at', sa.DateTime(timezone=True)),
        sa.UniqueConstraint('local_date', 'revision', name='daily_plans_date_revision'),
        sa.CheckConstraint('revision >= 1 AND version >= 1', name='daily_plans_positive_revision_version'),
        sa.CheckConstraint('base_active_revision > 0 AND base_active_revision < revision',
                           name='daily_plans_base_revision'),
        sa.CheckConstraint("status IN ('draft', 'active', 'superseded', 'closed')", name='daily_plans_status'),
        sa.CheckConstraint("(status = 'draft') = (approved_at IS NULL)", name='daily_plans_approval_time'),
        sa.CheckConstraint("(status = 'closed') = (closed_at IS NOT NULL)", name='daily_plans_close_time'),
        sa.CheckConstraint("isfinite(local_date) AND timezone <> ''", name='daily_plans_date_zone'),
    )
    op.create_index('daily_plans_one_active', 'daily_plans', ['local_date'], unique=True,
                    postgresql_where=sa.text("status = 'active'"))


def downgrade():
    raise RuntimeError('Daily plans preserve approval history. To roll back, restore a verified pre-upgrade backup.')
