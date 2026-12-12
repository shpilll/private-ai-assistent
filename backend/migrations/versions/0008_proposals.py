"""Store durable task proposals and request receipts."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0008_proposals"
down_revision = "0007_operation_audit"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "proposals",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("request_id", sa.Uuid(), nullable=False),
        sa.Column("origin", sa.String(16), nullable=False),
        sa.Column("actor", sa.Text(), nullable=False),
        sa.Column("allowed_actions", JSONB(), nullable=False),
        sa.Column("allowed_area_ids", JSONB(), nullable=False),
        sa.Column("operation", sa.String(16), nullable=False),
        sa.Column("target_id", sa.Integer()),
        sa.Column("area_id", sa.Integer(), nullable=False),
        sa.Column("payload", JSONB(), nullable=False),
        sa.Column("reason", sa.String(500), nullable=False),
        sa.Column("expected_versions", JSONB(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True)),
        sa.Column("result_task_id", sa.Integer()),
        sa.CheckConstraint("origin IN ('agent','scheduled')", name="proposal_origin"),
        sa.CheckConstraint("operation IN ('task_create','task_update','task_delete')", name="proposal_operation"),
        sa.CheckConstraint("(operation = 'task_create') = (target_id IS NULL)", name="proposal_target"),
        sa.CheckConstraint("status IN ('pending','approved','rejected','expired','conflict')", name="proposal_status"),
        sa.CheckConstraint("(status = 'pending') = (decided_at IS NULL)", name="proposal_decision_time"),
        sa.CheckConstraint("(status = 'approved') = (result_task_id IS NOT NULL)", name="proposal_result"),
        sa.CheckConstraint("expires_at > created_at", name="proposal_expiry"),
        sa.CheckConstraint("jsonb_typeof(payload) = 'object'", name="proposal_payload_object"),
    )
    op.create_table(
        "workflow_receipts",
        sa.Column("origin", sa.String(16), primary_key=True),
        sa.Column("request_id", sa.Uuid(), primary_key=True),
        sa.Column("digest", sa.String(64), nullable=False),
        sa.Column("scenario_key", sa.String(64)),
        sa.Column("proposal_id", sa.Uuid(), sa.ForeignKey("proposals.id")),
        sa.Column("task_id", sa.Integer()),
        sa.CheckConstraint("origin IN ('agent','scheduled')", name="receipt_origin"),
        sa.CheckConstraint("num_nonnulls(proposal_id, task_id) = 1", name="receipt_result"),
        sa.UniqueConstraint("proposal_id", name="receipt_proposal"),
    )
    op.create_index("ix_workflow_receipts_scenario_key", "workflow_receipts", ["scenario_key"])


def downgrade():
    raise RuntimeError("Proposals and workflow receipts preserve decisions. To roll back, restore a verified pre-upgrade backup.")
