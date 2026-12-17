"""Create the owner activity ledger."""

from alembic import op
import sqlalchemy as sa


revision = '0016_activity_tracker'
down_revision = '0015_owner_action_proposals'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'activities',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('task_id', sa.Integer(), sa.ForeignKey('tasks.id', ondelete='SET NULL')),
        sa.Column('category_id', sa.Integer(), sa.ForeignKey('categories.id', ondelete='SET NULL')),
        sa.Column('started_at', sa.DateTime(timezone=True)),
        sa.Column('ended_at', sa.DateTime(timezone=True)),
        sa.Column('local_date', sa.Date()),
        sa.Column('day_start_at', sa.DateTime(timezone=True)),
        sa.Column('day_end_at', sa.DateTime(timezone=True)),
        sa.Column('duration_seconds', sa.Integer()),
        sa.Column('outcome', sa.String(2000)),
        sa.Column('comment', sa.String(4000)),
        sa.Column('source', sa.String(16), nullable=False),
        sa.Column('state', sa.String(16), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False, server_default=sa.text('1')),
        sa.CheckConstraint('version >= 1', name='activity_version'),
        sa.CheckConstraint("source IN ('manual', 'timer')", name='activity_source'),
        sa.CheckConstraint("state IN ('recorded', 'running', 'cancelled')", name='activity_state'),
        sa.CheckConstraint(
            "state <> 'running' OR "
            "(source = 'timer' AND started_at IS NOT NULL AND ended_at IS NULL AND local_date IS NULL)",
            name='activity_running',
        ),
        sa.CheckConstraint(
            "((local_date IS NULL AND day_start_at IS NULL AND day_end_at IS NULL) OR "
            "(local_date IS NOT NULL AND isfinite(local_date) AND "
            "day_start_at IS NOT NULL AND day_end_at IS NOT NULL AND "
            "isfinite(day_start_at) AND isfinite(day_end_at) AND day_start_at < day_end_at))",
            name='activity_local_day',
        ),
        sa.CheckConstraint(
            "((started_at IS NULL AND ended_at IS NULL AND "
            "((local_date IS NOT NULL AND duration_seconds IS NOT NULL AND duration_seconds > 0) OR "
            "(local_date IS NULL AND duration_seconds IS NULL))) OR "
            "(started_at IS NOT NULL AND isfinite(started_at) AND "
            "date_trunc('second', started_at) = started_at AND local_date IS NULL AND "
            "((ended_at IS NULL AND duration_seconds IS NULL AND source = 'timer' AND state <> 'recorded') OR "
            "(ended_at IS NOT NULL AND isfinite(ended_at) AND ended_at > started_at AND "
            "duration_seconds IS NOT NULL AND duration_seconds = extract(epoch FROM ended_at - started_at)))))",
            name='activity_timing',
        ),
    )
    op.create_index('ix_activity_running', 'activities', ['state'], unique=True,
                    postgresql_where=sa.text("state = 'running'"))
    op.create_index('ix_activity_exact', 'activities', ['started_at'],
                    postgresql_where=sa.text("state <> 'cancelled'"))
    op.create_index('ix_activity_reported_day', 'activities', ['day_start_at'],
                    postgresql_where=sa.text("state <> 'cancelled'"))
    op.create_index('ix_activity_task', 'activities', ['task_id', 'id'])
    op.create_index('ix_activity_category', 'activities', ['category_id', 'id'])


def downgrade():
    raise RuntimeError("To roll back owner activities, restore a verified pre-upgrade backup.")
