"""Add owner learning roadmaps, topics, and the optional activity link."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = '0017_learning_tracker'
down_revision = '0016_activity_tracker'
branch_labels = None
depends_on = None


def _record_columns():
    return (
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('title', sa.String(200), nullable=False),
        sa.Column('description', sa.String(4000)),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False, server_default='1'),
    )


def upgrade():
    op.create_table(
        'learning_roadmaps', *_record_columns(),
        sa.Column('category_id', sa.Integer(), sa.ForeignKey('categories.id', ondelete='SET NULL')),
        sa.Column('learning_goal', sa.String(4000), nullable=False),
        sa.Column('status', sa.String(16), nullable=False),
        sa.CheckConstraint("status IN ('draft', 'active', 'archived')", name='learning_roadmap_status'),
        sa.CheckConstraint('version >= 1', name='learning_roadmap_version'),
    )
    op.create_index('ix_learning_roadmaps_category_id', 'learning_roadmaps', ['category_id'])
    op.create_table(
        'learning_topics', *_record_columns(),
        sa.Column('roadmap_id', sa.Integer(), sa.ForeignKey('learning_roadmaps.id', ondelete='RESTRICT'),
                  nullable=False),
        sa.Column('parent_id', sa.Integer(), sa.ForeignKey('learning_topics.id', ondelete='RESTRICT')),
        sa.Column('position', sa.Integer(), nullable=False),
        sa.Column('status', sa.String(24), nullable=False),
        sa.Column('archived', sa.Boolean(), nullable=False, server_default='false'),
        sa.Column('last_studied_on', sa.Date()),
        sa.Column('next_review_on', sa.Date()),
        sa.Column('linked_task_ids', postgresql.ARRAY(sa.Integer()), nullable=False),
        sa.Column('linked_note_ids', postgresql.ARRAY(sa.Integer()), nullable=False),
        sa.Column('linked_document_ids', postgresql.ARRAY(sa.Integer()), nullable=False),
        sa.CheckConstraint('position >= 0', name='learning_topic_position'),
        sa.CheckConstraint('parent_id IS NULL OR parent_id <> id', name='learning_topic_not_own_parent'),
        sa.CheckConstraint('version >= 1', name='learning_topic_version'),
    )
    op.create_index('ix_learning_topics_parent_id', 'learning_topics', ['parent_id'])
    op.create_index('ix_learning_topics_roadmap_order', 'learning_topics', ['roadmap_id', 'position', 'id'])
    op.add_column('activities', sa.Column('learning_topic_id', sa.Integer()))
    op.create_foreign_key('fk_activities_learning_topic', 'activities', 'learning_topics',
                          ['learning_topic_id'], ['id'], ondelete='SET NULL')
    op.create_index('ix_activities_learning_topic_id', 'activities', ['learning_topic_id'])


def downgrade():
    op.drop_index('ix_activities_learning_topic_id', table_name='activities')
    op.drop_constraint('fk_activities_learning_topic', 'activities', type_='foreignkey')
    op.drop_column('activities', 'learning_topic_id')
    op.drop_table('learning_topics')
    op.drop_table('learning_roadmaps')
