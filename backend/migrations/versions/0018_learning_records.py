"""Store explicit learning evidence and link a current review task."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = '0018_learning_records'
down_revision = '0017_learning_tracker'
branch_labels = None
depends_on = None

TOPIC_STATES = "('not_started', 'in_progress', 'mastered', 'needs_review')"


def upgrade():
    op.add_column('learning_topics', sa.Column('review_task_id', sa.Integer()))
    op.create_foreign_key('fk_learning_topics_review_task', 'learning_topics', 'tasks',
                          ['review_task_id'], ['id'], ondelete='SET NULL')
    op.create_index('ix_learning_topics_review_task_id', 'learning_topics', ['review_task_id'])
    op.create_check_constraint('learning_topic_status', 'learning_topics', f'status IN {TOPIC_STATES}')
    op.create_table(
        'learning_records',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('topic_id', sa.Integer(), sa.ForeignKey('learning_topics.id', ondelete='RESTRICT'), nullable=False),
        sa.Column('kind', sa.String(8), nullable=False),
        sa.Column('local_date', sa.Date(), nullable=False),
        sa.Column('previous_status', sa.String(24), nullable=False),
        sa.Column('status', sa.String(24), nullable=False),
        sa.Column('result', sa.String(4000)),
        sa.Column('gaps', sa.String(4000)),
        sa.Column('comment', sa.String(4000)),
        sa.Column('review_instructions', sa.String(4000)),
        sa.Column('next_review_on', sa.Date()),
        sa.Column('review_task_id', sa.Integer()),
        sa.Column('linked_task_ids', postgresql.ARRAY(sa.Integer()), nullable=False),
        sa.Column('linked_note_ids', postgresql.ARRAY(sa.Integer()), nullable=False),
        sa.Column('linked_document_ids', postgresql.ARRAY(sa.Integer()), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("kind IN ('study', 'review')", name='learning_record_kind'),
        sa.CheckConstraint(f'previous_status IN {TOPIC_STATES}', name='learning_record_previous_status'),
        sa.CheckConstraint(f'status IN {TOPIC_STATES}', name='learning_record_status'),
    )
    op.create_index('ix_learning_records_topic_date', 'learning_records', ['topic_id', 'local_date', 'id'])
    op.create_index('ix_learning_records_date', 'learning_records', ['local_date', 'id'])


def downgrade():
    raise RuntimeError("To roll back learning evidence, restore a verified pre-upgrade backup.")
