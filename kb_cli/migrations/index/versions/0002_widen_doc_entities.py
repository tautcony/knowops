"""Widen doc_entities.entity and entity_lower from 191 to 512 chars.

Revision ID: 0002_widen_doc_entities
Revises: 0001_initial_index
Create Date: 2026-12-09
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0002_widen_doc_entities"
down_revision = "0001_initial_index"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        return
    op.alter_column(
        "doc_entities",
        "entity",
        existing_type=sa.String(191),
        type_=sa.String(512),
        existing_nullable=False,
    )
    op.alter_column(
        "doc_entities",
        "entity_lower",
        existing_type=sa.String(191),
        type_=sa.String(512),
        existing_nullable=False,
    )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        return
    op.alter_column(
        "doc_entities",
        "entity_lower",
        existing_type=sa.String(512),
        type_=sa.String(191),
        existing_nullable=False,
    )
    op.alter_column(
        "doc_entities",
        "entity",
        existing_type=sa.String(512),
        type_=sa.String(191),
        existing_nullable=False,
    )
