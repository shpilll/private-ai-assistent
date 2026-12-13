"""Bind the immutable proposal snapshot separately from the request receipt."""
from alembic import op
import sqlalchemy as sa

revision = "0009_proposal_snapshot"
down_revision = "0008_proposals"
branch_labels = None
depends_on = None


def upgrade():
    # Earlier pending rows have no verified snapshot and fail closed at approval.
    # Terminal proposal results and request receipts remain readable and replayable.
    op.add_column("workflow_receipts", sa.Column("proposal_digest", sa.String(64)))
    op.create_check_constraint(
        "receipt_proposal_digest", "workflow_receipts",
        "proposal_digest IS NULL OR proposal_id IS NOT NULL",
    )


def downgrade():
    raise RuntimeError("Proposal approvals require snapshot verification. To roll back, restore a verified pre-upgrade backup.")
