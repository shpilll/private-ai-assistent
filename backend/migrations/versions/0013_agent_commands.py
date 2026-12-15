"""Store durable content-free results for structured owner commands."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


revision = '0013_agent_commands'
down_revision = '0012_plan_proposals'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'agent_command_receipts',
        sa.Column('request_id', sa.Uuid(), primary_key=True),
        sa.Column('digest', sa.String(64), nullable=False),
        sa.Column('result', JSONB(), nullable=False),
        sa.CheckConstraint("jsonb_typeof(result) = 'array' AND jsonb_array_length(result) BETWEEN 1 AND 8",
                           name='agent_command_result_array'),
    )


def downgrade():
    raise RuntimeError('Downgrading loses command replay protection. To roll back, restore a verified pre-upgrade backup.')
