"""Add denormalized graph_degree columns to docs_meta and code_symbols.

Revision ID: 0003_node_graph_degree
Revises: 0002_widen_doc_entities
Create Date: 2026-12-09
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

from kb_cli.core.search.degree import DEGREE_BACKFILL_STATEMENTS

revision = "0003_node_graph_degree"
down_revision = "0002_widen_doc_entities"
branch_labels = None
depends_on = None

# Ordered composite indexes let ``ORDER BY graph_degree DESC ... LIMIT n`` stop early.
_TARGETS = (
    ("docs_meta", "idx_docs_graph_degree", ["graph_degree DESC", "updated_at DESC", "doc_id"]),
    ("code_symbols", "idx_code_symbols_graph_degree", ["graph_degree DESC", "qualified_name", "symbol_id"]),
)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    for table, index_name, index_cols in _TARGETS:
        if not inspector.has_table(table):
            continue
        cols = {c["name"] for c in inspector.get_columns(table)}
        if "graph_degree" not in cols:
            op.add_column(
                table,
                sa.Column("graph_degree", sa.Integer(), nullable=False, server_default="0"),
            )
        existing = {i["name"] for i in sa.inspect(bind).get_indexes(table)}
        if index_name not in existing:
            op.create_index(index_name, table, [sa.text(c) for c in index_cols])
    if inspector.has_table("graph_edges") and inspector.has_table("code_edges"):
        for stmt in DEGREE_BACKFILL_STATEMENTS:
            bind.execute(sa.text(stmt))


def downgrade() -> None:
    for table, index_name, _cols in _TARGETS:
        op.drop_index(index_name, table_name=table)
        op.drop_column(table, "graph_degree")
