"""Initial jobs schema.

Revision ID: 0001_initial_jobs
Revises:
Create Date: 2026-12-07
"""

from __future__ import annotations

from alembic import op

from kb_cli.core.models.jobs import JobsBase

revision = "0001_initial_jobs"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    JobsBase.metadata.create_all(bind=bind, checkfirst=True)


def downgrade() -> None:
    bind = op.get_bind()
    JobsBase.metadata.drop_all(bind=bind, checkfirst=True)
