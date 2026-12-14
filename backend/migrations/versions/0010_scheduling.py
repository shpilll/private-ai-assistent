"""Add versioned owner calendar records without altering legacy records."""

from alembic import op
import sqlalchemy as sa


revision = '0010_scheduling'
down_revision = '0009_proposal_snapshot'
branch_labels = None
depends_on = None


def upgrade():
    settings = op.create_table(
        'scheduling_settings',
        sa.Column('id', sa.Integer, primary_key=True, autoincrement=False),
        sa.Column('timezone', sa.String(255)),
        sa.Column('daily_limit_minutes', sa.Integer),
        sa.Column('reserve_minutes', sa.Integer),
        sa.Column('version', sa.Integer, nullable=False, server_default=sa.text('1')),
        sa.CheckConstraint('id = 1', name='scheduling_settings_singleton'),
        sa.CheckConstraint('version >= 1', name='scheduling_settings_version'),
        sa.CheckConstraint('daily_limit_minutes > 0', name='scheduling_settings_daily_limit'),
        sa.CheckConstraint('reserve_minutes >= 0', name='scheduling_settings_reserve'),
        sa.CheckConstraint("timezone <> ''", name='scheduling_settings_timezone'),
    )
    op.bulk_insert(settings, [{'id': 1}])
    op.create_table(
        'scheduling_events',
        sa.Column('id', sa.Integer, primary_key=True),
        sa.Column('title', sa.String(200), nullable=False),
        sa.Column('description', sa.Text, nullable=False, server_default=sa.text("''")),
        sa.Column('category_id', sa.Integer, sa.ForeignKey('categories.id', ondelete='SET NULL')),
        sa.Column('start_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('end_at', sa.DateTime(timezone=True)),
        sa.Column('status', sa.String(16), nullable=False, server_default=sa.text("'scheduled'")),
        sa.Column('source', sa.String(16), nullable=False, server_default=sa.text("'owner_direct'")),
        sa.Column('version', sa.Integer, nullable=False, server_default=sa.text('1')),
        sa.CheckConstraint('version >= 1', name='scheduling_event_version'),
        sa.CheckConstraint("status IN ('scheduled', 'cancelled')", name='scheduling_event_status'),
        sa.CheckConstraint("source = 'owner_direct'", name='scheduling_event_source'),
        sa.CheckConstraint("length(trim(title)) > 0", name='scheduling_event_title'),
        sa.CheckConstraint(
            'isfinite(start_at) AND (end_at IS NULL OR (isfinite(end_at) AND start_at < end_at))',
            name='scheduling_event_interval',
        ),
    )
    op.create_index('ix_scheduling_events_start_at', 'scheduling_events', ['start_at'])
    op.create_index('ix_scheduling_events_end_at', 'scheduling_events', ['end_at'])
    op.execute('''
        CREATE FUNCTION scheduling_event_link_version() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            NEW.version := OLD.version + 1;
            RETURN NEW;
        END;
        $$
    ''')
    op.execute('''
        CREATE TRIGGER scheduling_event_link_version BEFORE UPDATE OF category_id ON scheduling_events
        FOR EACH ROW WHEN (OLD.category_id IS DISTINCT FROM NEW.category_id AND OLD.version = NEW.version)
        EXECUTE FUNCTION scheduling_event_link_version()
    ''')
    op.create_table(
        'scheduling_availability',
        sa.Column('id', sa.Integer, primary_key=True),
        sa.Column('state', sa.String(16), nullable=False),
        sa.Column('start_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('end_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('local_date', sa.Date),
        sa.Column('timezone', sa.String(255)),
        sa.Column('version', sa.Integer, nullable=False, server_default=sa.text('1')),
        sa.CheckConstraint('version >= 1', name='scheduling_availability_version'),
        sa.CheckConstraint("state IN ('free', 'busy', 'unknown')", name='scheduling_availability_state'),
        sa.CheckConstraint(
            'isfinite(start_at) AND isfinite(end_at) AND start_at < end_at',
            name='scheduling_availability_interval',
        ),
        sa.CheckConstraint(
            "(local_date IS NULL AND timezone IS NULL) OR "
            "(local_date IS NOT NULL AND isfinite(local_date) AND timezone IS NOT NULL AND timezone <> '')",
            name='scheduling_availability_date_zone',
        ),
    )
    op.create_index('ix_scheduling_availability_start_at', 'scheduling_availability', ['start_at'])
    op.create_index('ix_scheduling_availability_end_at', 'scheduling_availability', ['end_at'])


def downgrade():
    raise RuntimeError('To downgrade without losing scheduling records, restore a verified pre-upgrade backup.')
