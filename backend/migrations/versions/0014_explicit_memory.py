"""Add explicit owner memory with optional Note ownership."""

from alembic import op
import sqlalchemy as sa


revision = "0014_explicit_memory"
down_revision = "0013_agent_commands"
branch_labels = None
depends_on = None


def upgrade():
    # Keep logical Note edits separate from embedding jobs. PostgreSQL can
    # add these constant-default or nullable columns without rewriting Notes.
    op.add_column("notes", sa.Column("version", sa.Integer(), nullable=False, server_default="1"))
    op.add_column("notes", sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True))
    op.create_table(
        "explicit_memory",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("source", sa.String(16), server_default="owner_direct", nullable=False),
        sa.Column("title", sa.String(200), nullable=True),
        sa.Column("content", sa.String(8000), nullable=True),
        sa.Column("url", sa.String(2083), nullable=True),
        sa.Column("category_id", sa.Integer(), sa.ForeignKey("categories.id", ondelete="SET NULL"), nullable=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="SET NULL"), nullable=True),
        sa.Column("note_id", sa.Integer(), sa.ForeignKey("notes.id", ondelete="CASCADE"), unique=True, nullable=True),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(
            "(kind IN ('fact','preference','observation') AND title IS NOT NULL AND content IS NOT NULL "
            "AND url IS NULL AND note_id IS NULL) OR "
            "(kind = 'reference' AND title IS NOT NULL AND content IS NULL AND url IS NOT NULL AND note_id IS NULL) OR "
            "(kind = 'note' AND title IS NULL AND content IS NULL AND url IS NULL AND note_id IS NOT NULL "
            "AND category_id IS NULL AND project_id IS NULL)",
            name="explicit_memory_kind_fields",
        ),
        sa.CheckConstraint("source = 'owner_direct'", name="explicit_memory_owner_source"),
        sa.CheckConstraint("version > 0", name="explicit_memory_version"),
    )
    op.create_index("ix_explicit_memory_category_id", "explicit_memory", ["category_id"])
    op.create_index("ix_explicit_memory_project_id", "explicit_memory", ["project_id"])


def downgrade():
    raise RuntimeError("Downgrading loses explicit memory. To roll back, restore a verified pre-upgrade backup.")
