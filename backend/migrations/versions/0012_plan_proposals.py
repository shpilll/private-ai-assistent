"""Extend the Phase 2 proposal and receipt tables to owner plan approvals."""

from alembic import op
import sqlalchemy as sa


revision = '0012_plan_proposals'
down_revision = '0011_daily_plans'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('proposals', sa.Column('result_plan_id', sa.Integer()))
    op.alter_column('proposals', 'area_id', existing_type=sa.Integer(), nullable=True)
    for constraint in ('proposal_origin', 'proposal_operation', 'proposal_result'):
        op.drop_constraint(constraint, 'proposals', type_='check')
    op.create_check_constraint(
        'proposal_origin', 'proposals',
        "(operation = 'plan_activate' AND origin = 'owner_http') OR "
        "(operation <> 'plan_activate' AND origin IN ('agent','scheduled'))",
    )
    op.create_check_constraint(
        'proposal_operation', 'proposals', "operation IN ('task_create','task_update','task_delete','plan_activate')",
    )
    op.create_check_constraint('proposal_area', 'proposals', "(operation = 'plan_activate') = (area_id IS NULL)")
    op.create_check_constraint(
        'proposal_result', 'proposals',
        "(status = 'approved' AND operation <> 'plan_activate') = (result_task_id IS NOT NULL) AND "
        "(status = 'approved' AND operation = 'plan_activate') = (result_plan_id IS NOT NULL) AND "
        "(result_plan_id IS NULL OR result_plan_id = target_id)",
    )

    op.drop_constraint('receipt_origin', 'workflow_receipts', type_='check')
    op.create_check_constraint(
        'receipt_origin', 'workflow_receipts',
        "origin IN ('agent','scheduled','owner_http') AND "
        "(origin <> 'owner_http' OR (proposal_id IS NOT NULL AND scenario_key IS NULL AND proposal_digest IS NOT NULL))",
    )


def downgrade():
    raise RuntimeError('Plan proposals preserve approval history. To roll back, restore a verified pre-upgrade backup.')
