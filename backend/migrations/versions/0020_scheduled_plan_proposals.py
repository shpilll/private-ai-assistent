"""Persist scheduled report snapshots and permit sealed worker plan proposals."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision = '0020_scheduled_plan_proposals'
down_revision = '0019_automation'
branch_labels = None
depends_on = None


def upgrade():
    op.drop_constraint('proposal_origin', 'proposals', type_='check')
    op.create_check_constraint(
        'proposal_origin', 'proposals',
        "(operation IN ('plan_activate','owner_action') AND origin = 'owner_http') OR "
        "(operation = 'plan_activate' AND origin = 'scheduled' AND actor = 'plan_worker' AND "
        "allowed_actions = '[\"plan_adapt\"]'::jsonb AND allowed_area_ids = '[]'::jsonb) OR "
        "(operation IN ('task_create','task_update','task_delete') AND origin IN ('agent','scheduled'))",
    )
    op.create_table(
        'automation_reports',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('kind', sa.String(32), nullable=False),
        sa.Column('local_date', sa.Date(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('report', postgresql.JSONB(), nullable=False),
        sa.CheckConstraint("kind IN ('evening', 'weekly')", name='automation_reports_kind'),
        sa.CheckConstraint("jsonb_typeof(report) = 'object'", name='automation_reports_object'),
        sa.UniqueConstraint('kind', 'local_date', name='automation_reports_occurrence'),
    )


def downgrade():
    raise RuntimeError('To roll back scheduled reports and proposals, restore a verified pre-upgrade backup.')
