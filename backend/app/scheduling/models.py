"""Owner calendar records stored independently of tasks and plans."""

from datetime import UTC, date, datetime

from sqlalchemy import CheckConstraint, Date, DateTime, ForeignKey, Index, Integer, String, Text, event, text
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import TypeDecorator

from app.db.database import Base


class UtcDateTime(TypeDecorator[datetime]):
    impl = DateTime(timezone=True)
    cache_ok = True

    def process_result_value(self, value, dialect):
        return value.astimezone(UTC) if value is not None else None


class SchedulingSettings(Base):
    __tablename__ = 'scheduling_settings'
    __table_args__ = (
        CheckConstraint('id = 1', name='scheduling_settings_singleton'),
        CheckConstraint('version >= 1', name='scheduling_settings_version'),
        CheckConstraint('daily_limit_minutes > 0', name='scheduling_settings_daily_limit'),
        CheckConstraint('reserve_minutes >= 0', name='scheduling_settings_reserve'),
        CheckConstraint("timezone <> ''", name='scheduling_settings_timezone'),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    timezone: Mapped[str | None] = mapped_column(String(255))
    daily_limit_minutes: Mapped[int | None]
    reserve_minutes: Mapped[int | None]
    version: Mapped[int] = mapped_column(server_default=text('1'))


class Event(Base):
    __tablename__ = 'scheduling_events'
    __table_args__ = (
        CheckConstraint('version >= 1', name='scheduling_event_version'),
        CheckConstraint("status IN ('scheduled', 'cancelled')", name='scheduling_event_status'),
        CheckConstraint("source = 'owner_direct'", name='scheduling_event_source'),
        CheckConstraint("length(trim(title)) > 0", name='scheduling_event_title'),
        CheckConstraint(
            'isfinite(start_at) AND (end_at IS NULL OR (isfinite(end_at) AND start_at < end_at))',
            name='scheduling_event_interval',
        ),
        Index('ix_scheduling_events_start_at', 'start_at'),
        Index('ix_scheduling_events_end_at', 'end_at'),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, server_default=text("''"))
    category_id: Mapped[int | None] = mapped_column(ForeignKey('categories.id', ondelete='SET NULL'))
    start_at: Mapped[datetime] = mapped_column(UtcDateTime())
    end_at: Mapped[datetime | None] = mapped_column(UtcDateTime())
    status: Mapped[str] = mapped_column(String(16), server_default=text("'scheduled'"))
    source: Mapped[str] = mapped_column(String(16), server_default=text("'owner_direct'"))
    version: Mapped[int] = mapped_column(server_default=text('1'))


class Availability(Base):
    __tablename__ = 'scheduling_availability'
    __table_args__ = (
        CheckConstraint('version >= 1', name='scheduling_availability_version'),
        CheckConstraint("state IN ('free', 'busy', 'unknown')", name='scheduling_availability_state'),
        CheckConstraint(
            'isfinite(start_at) AND isfinite(end_at) AND start_at < end_at',
            name='scheduling_availability_interval',
        ),
        CheckConstraint(
            "(local_date IS NULL AND timezone IS NULL) OR "
            "(local_date IS NOT NULL AND isfinite(local_date) AND timezone IS NOT NULL AND timezone <> '')",
            name='scheduling_availability_date_zone',
        ),
        Index('ix_scheduling_availability_start_at', 'start_at'),
        Index('ix_scheduling_availability_end_at', 'end_at'),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    state: Mapped[str] = mapped_column(String(16))
    start_at: Mapped[datetime] = mapped_column(UtcDateTime())
    end_at: Mapped[datetime] = mapped_column(UtcDateTime())
    local_date: Mapped[date | None] = mapped_column(Date)
    timezone: Mapped[str | None] = mapped_column(String(255))
    version: Mapped[int] = mapped_column(server_default=text('1'))


@event.listens_for(SchedulingSettings.__table__, 'after_create')
def _seed_settings(table, connection, **kwargs):
    connection.execute(table.insert().values(id=1))


@event.listens_for(Event.__table__, 'after_create')
def _version_category_detachment(table, connection, **kwargs):
    # Match the schema of the table, including test schemas translated by SQLAlchemy.
    schema = connection.schema_for_object(table)
    prefix = f'{connection.dialect.identifier_preparer.quote_schema(schema)}.' if schema else ''
    connection.exec_driver_sql(f'''
        CREATE OR REPLACE FUNCTION {prefix}scheduling_event_link_version() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            NEW.version := OLD.version + 1;
            RETURN NEW;
        END;
        $$
    ''')
    connection.exec_driver_sql(f'''
        CREATE TRIGGER scheduling_event_link_version BEFORE UPDATE OF category_id ON {prefix}scheduling_events
        FOR EACH ROW WHEN (OLD.category_id IS DISTINCT FROM NEW.category_id AND OLD.version = NEW.version)
        EXECUTE FUNCTION {prefix}scheduling_event_link_version()
    ''')
