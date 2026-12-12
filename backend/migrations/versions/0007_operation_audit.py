"""Store compact append-only command audit events and trusted task provenance."""
from alembic import op
import sqlalchemy as sa

revision = "0007_operation_audit"
down_revision = "0006_lifeos_core"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "operation_audit",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("request_id", sa.Uuid(), nullable=False),
        sa.Column("origin", sa.String(16), nullable=False),
        sa.Column("actor_class", sa.String(24), nullable=False),
        sa.Column("operation", sa.String(24), nullable=False),
        sa.Column("object_type", sa.String(16), nullable=False),
        sa.Column("object_id", sa.Integer(), nullable=False),
        sa.Column("result", sa.String(16), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.execute("""
        CREATE FUNCTION prevent_operation_audit_rewrite() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE integrity_constraint_violation USING MESSAGE = 'Operation audit is append-only';
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER operation_audit_append_only
        BEFORE UPDATE OR DELETE OR TRUNCATE ON operation_audit
        FOR EACH STATEMENT EXECUTE FUNCTION prevent_operation_audit_rewrite()
    """)

    op.drop_constraint("task_source", "tasks", type_="check")
    op.create_check_constraint(
        "task_source", "tasks",
        "source IN ('legacy_unknown','owner_direct','agent','scheduled','approved_proposal')",
    )


def downgrade():
    raise RuntimeError("Operation audit preserves command history. To roll back, restore a verified pre-upgrade backup.")
