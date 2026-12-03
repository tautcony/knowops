-- KnowOps Lite 本地 SQLite FTS5 索引建表 DDL
-- 文件路径: kb/index/fts.sqlite
-- 本数据库为派生索引，随时可通过 `kb-cli index --rebuild` 原子重建。

PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;

-- 1. 文档级结构化元数据表（支撑多维过滤与目录查询）
CREATE TABLE IF NOT EXISTS docs_meta (
    doc_id          TEXT PRIMARY KEY,
    path            TEXT NOT NULL,
    title           TEXT NOT NULL,
    category        TEXT NOT NULL,
    scenario        TEXT NOT NULL,
    summary         TEXT NOT NULL,
    tag_type        TEXT,
    tags_json       TEXT NOT NULL DEFAULT '[]',   -- 合并 tags + curated.extra_tags
    entities_json   TEXT NOT NULL DEFAULT '[]',
    owner           TEXT,
    status          TEXT NOT NULL,                -- draft | reviewed | published | deprecated
    revision        INTEGER NOT NULL DEFAULT 1,
    update_state    TEXT NOT NULL DEFAULT 'synced',
    source_id       TEXT NOT NULL,
    source_type     TEXT NOT NULL,
    source_key      TEXT NOT NULL,
    content_hash    TEXT NOT NULL,
    curated_notes   TEXT,
    updated_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_docs_cat_scn ON docs_meta(category, scenario);
CREATE INDEX IF NOT EXISTS idx_docs_status ON docs_meta(status, update_state);
CREATE INDEX IF NOT EXISTS idx_docs_owner ON docs_meta(owner);
CREATE INDEX IF NOT EXISTS idx_docs_source ON docs_meta(source_id);

-- 2. 章节级 FTS5 全文索引表（支撑 BM25 排序与精确行号命中）
CREATE VIRTUAL TABLE IF NOT EXISTS sections_fts USING fts5(
    doc_id UNINDEXED,
    title,
    heading,
    anchor UNINDEXED,
    start_line UNINDEXED,
    end_line UNINDEXED,
    content,
    tags,
    entities,
    tokenize = 'unicode61'
);

-- 3. 文档关联图边表（支撑 `kb-cli expand` 正向/反向扩展与 `kb-cli validate` 断链检查）
CREATE TABLE IF NOT EXISTS doc_relations (
    source_doc_id   TEXT NOT NULL,
    relation_type   TEXT NOT NULL,
    target_doc_id   TEXT NOT NULL,
    note            TEXT,
    PRIMARY KEY (source_doc_id, relation_type, target_doc_id)
);

CREATE INDEX IF NOT EXISTS idx_rel_target ON doc_relations(target_doc_id);
