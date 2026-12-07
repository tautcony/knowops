"""Initial index schema.

Revision ID: 0001_initial_index
Revises:
Create Date: 2026-12-07
"""

from __future__ import annotations

from alembic import op

from kb_cli.core.models.index import IndexBase

revision = "0001_initial_index"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    IndexBase.metadata.create_all(bind=bind, checkfirst=True)


def downgrade() -> None:
    bind = op.get_bind()
    IndexBase.metadata.drop_all(bind=bind, checkfirst=True)
