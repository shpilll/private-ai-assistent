"""Preserve legacy knowledge records and introduce owner-managed LifeOS fields."""
from alembic import op
import sqlalchemy as sa

revision = "0006_lifeos_core"
down_revision = "0005_chat"
branch_labels = None
depends_on = None

TASK_STATES = "('inbox','todo','in_progress','waiting','deferred','done','cancelled')"
SEEDS = (
    ("Поиск работы", 5, "L2"), ("Python Core", 4, "L2"),
    ("AI Engineering", 4, "L2"), ("Университет", 5, "L1"),
    ("Магистратура", 2, "L1"), ("Собственные проекты", 3, "L1"),
    ("Личная жизнь", 2, "L0"),
)


def upgrade():
    op.add_column("categories", sa.Column("strategic_priority", sa.Integer(), nullable=False, server_default="3"))
    op.add_column("categories", sa.Column("autonomy_level", sa.String(2), nullable=False, server_default="L0"))
    op.add_column("categories", sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.true()))
    op.create_check_constraint("area_priority", "categories", "strategic_priority BETWEEN 1 AND 5")
    op.create_check_constraint("area_autonomy", "categories", "autonomy_level IN ('L0','L1','L2')")
    for title, priority, level in SEEDS:
        op.get_bind().execute(sa.text("""
            INSERT INTO categories(title,strategic_priority,autonomy_level)
            SELECT CAST(:title AS varchar),:priority,:level WHERE NOT EXISTS (SELECT 1 FROM categories WHERE title=:title)
        """), {"title": title, "priority": priority, "level": level})

    for table in ("goals", "projects"):
        op.add_column(table, sa.Column("status", sa.String(16), nullable=False, server_default="active"))
        op.create_check_constraint(f"{table}_status", table, "status IN ('active','done','cancelled')")
    op.add_column("goals", sa.Column("success_criteria", sa.Text(), nullable=False, server_default=""))
    op.add_column("projects", sa.Column("goal_id", sa.Integer(), sa.ForeignKey("goals.id", ondelete="SET NULL")))

    op.drop_constraint("task_status", "tasks", type_="check")
    op.drop_constraint("task_priority", "tasks", type_="check")
    op.create_check_constraint("task_status", "tasks", f"status IN {TASK_STATES}")
    op.create_check_constraint("task_priority", "tasks", "priority IN ('critical','high','normal','low')")
    for column in ("due_at", "completed_at", "deferred_until", "created_at", "updated_at"):
        op.add_column("tasks", sa.Column(column, sa.DateTime(timezone=True)))
    # Set insert defaults after adding nullable timestamps to preserve unknown legacy times.
    for column in ("created_at", "updated_at"):
        op.alter_column("tasks", column, server_default=sa.func.now())
    op.add_column("tasks", sa.Column("source", sa.String(24), nullable=False, server_default="legacy_unknown"))
    op.alter_column("tasks", "source", server_default="owner_direct")
    op.create_check_constraint("task_source", "tasks", "source IN ('legacy_unknown','owner_direct')")
    op.add_column("tasks", sa.Column("version", sa.Integer(), nullable=False, server_default="1"))
    op.add_column("tasks", sa.Column("estimated_minutes", sa.Integer()))
    op.add_column("tasks", sa.Column("waiting_reason", sa.Text()))
    op.create_check_constraint("task_version", "tasks", "version >= 1")
    op.create_check_constraint("task_estimate", "tasks", "estimated_minutes > 0")
    op.create_table("task_status_history",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("task_id", sa.Integer(), sa.ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False),
        sa.Column("from_status", sa.String(16), nullable=False),
        sa.Column("to_status", sa.String(16), nullable=False),
        sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(f"from_status IN {TASK_STATES}", name="history_from_status"),
        sa.CheckConstraint(f"to_status IN {TASK_STATES}", name="history_to_status"),
        sa.CheckConstraint("from_status <> to_status", name="history_status_change"),
    )


def downgrade():
    raise RuntimeError("LifeOS core has owner-managed data. To roll back, restore a verified pre-upgrade backup.")
