"""Durable automation settings, jobs, and notification delivery."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision = '0019_automation'
down_revision = '0018_learning_records'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'automation_settings',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column('config', postgresql.JSONB(), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.CheckConstraint('id = 1', name='automation_settings_singleton'),
        sa.CheckConstraint('version >= 1', name='automation_settings_version'),
    )
    op.create_table(
        'automation_jobs',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('kind', sa.String(32), nullable=False),
        sa.Column('key', sa.String(255), nullable=False, unique=True),
        sa.Column('due_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('available_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('payload', postgresql.JSONB(), nullable=False),
        sa.Column('state', sa.String(16), nullable=False),
        sa.Column('attempts', sa.Integer(), nullable=False),
        sa.CheckConstraint("kind IN ('morning', 'reminder', 'adaptation', 'evening', 'weekly')",
                           name='automation_jobs_kind'),
        sa.CheckConstraint("state IN ('pending', 'done', 'failed', 'skipped')", name='automation_jobs_state'),
        sa.CheckConstraint('attempts BETWEEN 0 AND 3', name='automation_jobs_attempts'),
        sa.CheckConstraint('due_at < expires_at', name='automation_jobs_duration'),
    )
    op.create_table(
        'notifications',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('kind', sa.String(32), nullable=False),
        sa.Column('key', sa.String(255), nullable=False, unique=True),
        sa.Column('entity_type', sa.String(32)),
        sa.Column('entity_id', sa.Integer()),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('available_at', sa.DateTime(timezone=True)),
        sa.Column('lease_until', sa.DateTime(timezone=True)),
        sa.Column('payload', postgresql.JSONB(), nullable=False),
        sa.Column('state', sa.String(16), nullable=False),
        sa.Column('attempts', sa.Integer(), nullable=False),
        sa.CheckConstraint("state IN ('pending', 'done', 'failed', 'skipped')", name='notifications_state'),
        sa.CheckConstraint('attempts BETWEEN 0 AND 3', name='notifications_attempts'),
        sa.CheckConstraint('(entity_type IS NULL) = (entity_id IS NULL)', name='notifications_entity_pair'),
        sa.CheckConstraint("lease_until IS NULL OR state = 'pending'", name='notifications_pending_lease'),
    )
    for table in ('automation_jobs', 'notifications'):
        predicate = sa.text("state = 'pending'")
        op.create_index(f'ix_{table}_ready', table, ['available_at', 'id'], postgresql_where=predicate)
        op.create_index(f'ix_{table}_expiry', table, ['expires_at', 'id'], postgresql_where=predicate)


def downgrade():
    raise RuntimeError('To roll back automation state, restore a verified pre-upgrade backup.')
