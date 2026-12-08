"""add skill_executions table (Agent Skills observability)

Revision ID: b7c8d9e0f1a2
Revises: f2a3b4c5d6e7
Create Date: 2026-12-09 12:00:00

Created only if absent: ``Base.metadata.create_all`` at startup may already
have made it on databases that run without migrations.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op


revision: str = "b7c8d9e0f1a2"
down_revision: str | Sequence[str] | None = "f2a3b4c5d6e7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    if sa.inspect(op.get_bind()).has_table("skill_executions"):
        return
    op.create_table(
        "skill_executions",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("run_id", sa.String(length=36), nullable=False),
        sa.Column("session_id", sa.String(length=128), nullable=False),
        sa.Column("skills", sa.String(length=512), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("selection", sa.String(length=16), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
        sa.Column("details", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_skill_executions_run_id", "skill_executions", ["run_id"], unique=True)
    op.create_index("ix_skill_executions_session_id", "skill_executions", ["session_id"])
    op.create_index("ix_skill_executions_status", "skill_executions", ["status"])
    op.create_index("ix_skill_executions_created_at", "skill_executions", ["created_at"])
    op.create_index(
        "idx_skill_exec_session_created", "skill_executions", ["session_id", "created_at"]
    )


def downgrade() -> None:
    op.drop_table("skill_executions")
