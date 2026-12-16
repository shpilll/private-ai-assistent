"""Extend sealed proposals and their terminal results to owner review actions."""

from alembic import op
import sqlalchemy as sa


revision = '0015_owner_action_proposals'
down_revision = '0014_explicit_memory'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('proposals', sa.Column('result_object_id', sa.Integer()))
    op.add_column('proposals', sa.Column('result_object_type', sa.String(16)))
    for constraint in ('proposal_origin', 'proposal_operation', 'proposal_target', 'proposal_area', 'proposal_result'):
        op.drop_constraint(constraint, 'proposals', type_='check')
    op.create_check_constraint(
        'proposal_origin', 'proposals',
        "(operation IN ('plan_activate','owner_action') AND origin = 'owner_http') OR "
        "(operation IN ('task_create','task_update','task_delete') AND origin IN ('agent','scheduled'))",
    )
    op.create_check_constraint(
        'proposal_operation', 'proposals',
        "operation IN ('task_create','task_update','task_delete','plan_activate','owner_action')",
    )
    op.create_check_constraint(
        'proposal_target', 'proposals',
        "((operation = 'task_create') OR (operation = 'owner_action' "
        "AND payload->>'operation' = 'propose_task')) = (target_id IS NULL)",
    )
    op.create_check_constraint(
        'proposal_area', 'proposals', "(operation IN ('plan_activate','owner_action')) = (area_id IS NULL)",
    )
    op.create_check_constraint(
        'proposal_result', 'proposals',
        "(status = 'approved' AND operation IN ('task_create','task_update','task_delete')) "
        "= (result_task_id IS NOT NULL) AND "
        "(status = 'approved' AND operation = 'plan_activate') = (result_plan_id IS NOT NULL) AND "
        "(result_plan_id IS NULL OR result_plan_id = target_id) AND "
        "(status = 'approved' AND operation = 'owner_action') = (result_object_id IS NOT NULL) AND "
        "(result_object_id IS NULL) = (result_object_type IS NULL) AND "
        "(result_object_id IS NULL OR (result_object_id > 0 "
        "AND (target_id IS NULL OR result_object_id = target_id) "
        "AND result_object_type = CASE payload->>'operation' "
        "WHEN 'update_goal' THEN 'goal' WHEN 'propose_memory_deletion' THEN 'memory' ELSE 'task' END))",
    )
    op.create_check_constraint(
        'proposal_owner_action', 'proposals',
        "operation <> 'owner_action' OR COALESCE(payload->>'operation' IN "
        "('propose_task','propose_task_deletion','update_goal','propose_memory_deletion'), false)",
    )


def downgrade():
    raise RuntimeError('Owner action proposals preserve approval history. To roll back, restore a verified pre-upgrade backup.')
