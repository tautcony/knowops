"""ORM models for the derived knowledge index database (index.sqlite / MySQL)."""

from __future__ import annotations

from sqlalchemy import Float, Index, Integer, String, Text, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class IndexBase(DeclarativeBase):
    """Declarative base for index database models."""


class IndexMeta(IndexBase):
    __tablename__ = "index_meta"

    key: Mapped[str] = mapped_column(String(191), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)


class DocsMeta(IndexBase):
    __tablename__ = "docs_meta"
    __table_args__ = (
        Index("idx_docs_cat_scn", "category", "scenario"),
        Index("idx_docs_status", "status", "update_state"),
        Index("idx_docs_owner", "owner"),
        Index("idx_docs_source", "source_id"),
        Index("idx_docs_graph_degree", text("graph_degree DESC"), text("updated_at DESC"), "doc_id"),
    )

    doc_id: Mapped[str] = mapped_column(String(191), primary_key=True)
    # Denormalized count of active graph_edges touching this doc; refreshed by project_graph_in_tx.
    graph_degree: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    path: Mapped[str] = mapped_column(String(512), nullable=False)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    category: Mapped[str] = mapped_column(String(128), nullable=False)
    scenario: Mapped[str] = mapped_column(String(128), nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    tags_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]", server_default="[]")
    entities_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]", server_default="[]")
    owner: Mapped[str | None] = mapped_column(String(191), nullable=True)
    status: Mapped[str] = mapped_column(String(64), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    update_state: Mapped[str] = mapped_column(String(64), nullable=False, default="synced", server_default="synced")
    source_id: Mapped[str] = mapped_column(String(191), nullable=False)
    source_type: Mapped[str] = mapped_column(String(64), nullable=False)
    source_key: Mapped[str] = mapped_column(String(512), nullable=False)
    content_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    curated_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    llm_processing_state: Mapped[str] = mapped_column(
        String(64), nullable=False, default="not_processed", server_default="not_processed"
    )
    base_fingerprint: Mapped[str | None] = mapped_column(String(128), nullable=True)
    source_file_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    markdown_links_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]", server_default="[]")
    updated_at: Mapped[str] = mapped_column(String(64), nullable=False)


class DocTag(IndexBase):
    __tablename__ = "doc_tags"
    __table_args__ = (
        Index("idx_doc_tags_lower", "tag_lower"),
        Index("idx_doc_tags_namespace", "namespace"),
        Index("idx_doc_tags_origin", "origin"),
    )

    doc_id: Mapped[str] = mapped_column(String(191), primary_key=True)
    tag: Mapped[str] = mapped_column(String(255), nullable=False)
    tag_lower: Mapped[str] = mapped_column(String(191), primary_key=True)
    namespace: Mapped[str] = mapped_column(String(64), nullable=False, default="topic", server_default="topic")
    origin: Mapped[str] = mapped_column(String(64), nullable=False, default="rule", server_default="rule")
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)


class SymbolTag(IndexBase):
    __tablename__ = "symbol_tags"
    __table_args__ = (Index("idx_symbol_tags_lower", "tag_lower"),)

    symbol_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    tag: Mapped[str] = mapped_column(String(255), nullable=False)
    tag_lower: Mapped[str] = mapped_column(String(191), primary_key=True)
    namespace: Mapped[str] = mapped_column(String(64), nullable=False, default="topic", server_default="topic")
    origin: Mapped[str] = mapped_column(String(64), nullable=False, default="ast", server_default="ast")


class DocEntity(IndexBase):
    __tablename__ = "doc_entities"
    __table_args__ = (Index("idx_doc_entities_lower", "entity_lower"),)

    doc_id: Mapped[str] = mapped_column(String(191), primary_key=True)
    entity: Mapped[str] = mapped_column(String(512), primary_key=True)
    entity_lower: Mapped[str] = mapped_column(String(512), nullable=False)
    entity_kind: Mapped[str | None] = mapped_column(String(64), nullable=True)


class GraphNode(IndexBase):
    __tablename__ = "graph_nodes"

    node_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    node_type: Mapped[str] = mapped_column(String(64), nullable=False)
    content_revision: Mapped[str | None] = mapped_column(String(128), nullable=True)
    content_json: Mapped[str] = mapped_column(Text, nullable=False)


class GraphEdge(IndexBase):
    __tablename__ = "graph_edges"
    __table_args__ = (
        Index("idx_graph_edges_source_type", "source_node_id", "predicate", "effective_state"),
        Index("idx_graph_edges_target_type", "target_node_id", "predicate", "effective_state"),
    )

    edge_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    source_node_id: Mapped[str] = mapped_column(String(255), nullable=False)
    predicate: Mapped[str] = mapped_column(String(128), nullable=False)
    target_node_id: Mapped[str] = mapped_column(String(255), nullable=False)
    resolution_state: Mapped[str] = mapped_column(String(64), nullable=False)
    review_state: Mapped[str] = mapped_column(String(64), nullable=False)
    effective_state: Mapped[str] = mapped_column(String(64), nullable=False)
    origins_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]", server_default="[]")
    updated_at: Mapped[str | None] = mapped_column(String(64), nullable=True)
    edge_json: Mapped[str] = mapped_column(Text, nullable=False)


class GraphEvidence(IndexBase):
    __tablename__ = "graph_evidence"
    __table_args__ = (
        Index("idx_graph_evidence_edge", "edge_id"),
        Index("idx_graph_evidence_origin", "origin"),
    )

    evidence_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    edge_id: Mapped[str] = mapped_column(String(255), nullable=False)
    origin: Mapped[str] = mapped_column(String(64), nullable=False)
    producer: Mapped[str] = mapped_column(String(191), nullable=False)
    source_revision: Mapped[str | None] = mapped_column(String(128), nullable=True)
    locator_json: Mapped[str] = mapped_column(Text, nullable=False)
    evidence_json: Mapped[str] = mapped_column(Text, nullable=False)


class DocReferenceDep(IndexBase):
    __tablename__ = "doc_reference_deps"
    __table_args__ = (Index("idx_doc_reference_deps_ref", "reference_doc_id"),)

    dependent_doc_id: Mapped[str] = mapped_column(String(191), primary_key=True)
    reference_doc_id: Mapped[str] = mapped_column(String(191), primary_key=True)
    base_fingerprint: Mapped[str] = mapped_column(String(128), nullable=False, default="", server_default="")


class CodeSymbol(IndexBase):
    __tablename__ = "code_symbols"
    __table_args__ = (
        Index("idx_code_symbols_name", "name"),
        Index("idx_code_symbols_qname", "qualified_name"),
        Index("idx_code_symbols_doc", "doc_id"),
        Index("idx_code_symbols_file", "repo_id", "file_path"),
        Index("idx_code_symbols_graph_degree", text("graph_degree DESC"), "qualified_name", "symbol_id"),
    )

    symbol_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    # Denormalized count of code_edges touching this symbol; refreshed by project_graph_in_tx.
    graph_degree: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    doc_id: Mapped[str | None] = mapped_column(String(191), nullable=True)
    repo_id: Mapped[str] = mapped_column(String(128), nullable=False)
    commit_sha: Mapped[str] = mapped_column(String(64), nullable=False)
    file_path: Mapped[str] = mapped_column(String(512), nullable=False)
    lang: Mapped[str] = mapped_column(String(32), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    qualified_name: Mapped[str] = mapped_column(String(512), nullable=False)
    signature: Mapped[str | None] = mapped_column(Text, nullable=True)
    start_line: Mapped[int] = mapped_column(Integer, nullable=False)
    end_line: Mapped[int] = mapped_column(Integer, nullable=False)


class CodeEdge(IndexBase):
    __tablename__ = "code_edges"
    __table_args__ = (
        Index("idx_code_edges_target_id", "target_symbol_id"),
        Index("idx_code_edges_target_name", "target_name"),
    )

    source_symbol_id: Mapped[str] = mapped_column(String(191), primary_key=True)
    edge_type: Mapped[str] = mapped_column(String(32), primary_key=True)
    target_symbol_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    target_name: Mapped[str] = mapped_column(String(191), primary_key=True)
    resolution_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="resolved", server_default="resolved"
    )
    commit_sha: Mapped[str] = mapped_column(String(64), nullable=False)
    file_path: Mapped[str] = mapped_column(String(512), nullable=False)
    line_no: Mapped[int] = mapped_column(Integer, primary_key=True)
    col_no: Mapped[int] = mapped_column(Integer, primary_key=True, default=0, server_default="0")
