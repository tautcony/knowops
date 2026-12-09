"""Denormalized node degree maintenance for the graph view."""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.orm import Session

# Docs: active graph edges in either direction. Symbols: code_edges in either direction.
DEGREE_BACKFILL_STATEMENTS = (
    """
    UPDATE docs_meta SET graph_degree = (
        SELECT COUNT(*) FROM graph_edges g
        WHERE g.effective_state = 'active' AND g.source_node_id = 'doc:' || docs_meta.doc_id
    ) + (
        SELECT COUNT(*) FROM graph_edges g
        WHERE g.effective_state = 'active' AND g.target_node_id = 'doc:' || docs_meta.doc_id
          AND g.source_node_id <> g.target_node_id
    )
    """,
    """
    UPDATE code_symbols SET graph_degree = (
        SELECT COUNT(*) FROM code_edges e WHERE e.source_symbol_id = code_symbols.symbol_id
    ) + (
        SELECT COUNT(*) FROM code_edges e
        WHERE e.target_symbol_id = code_symbols.symbol_id
          AND e.source_symbol_id <> e.target_symbol_id
    )
    """,
)


def refresh_node_degrees(session: Session) -> None:
    """Recompute ``graph_degree`` for every doc and symbol (single pass, index-backed)."""
    for stmt in DEGREE_BACKFILL_STATEMENTS:
        session.execute(text(stmt))
