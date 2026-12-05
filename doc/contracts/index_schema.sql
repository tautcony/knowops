-- KnowOps Lite 本地 SQLite 元数据、关系图与 CodeGraph 建表 DDL
-- 文件路径: kb/index/index.sqlite（派生数据，已列入 .gitignore，严禁入 Git）
-- 设计原则: 仅存结构化元数据、标签、实体、关联边与代码 CodeGraph，不冗余存储 doc.md 正文；
--          自然语言正文检索先通过本库按分类/标签/实体/关联缩圈，再对候选 doc.md 定向 rg(ripgrep)。
-- 随时可通过 `kb-cli index --rebuild` 在事务内重建；禁止在 WAL 活跃状态下热 rename 替换。

PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;

-- 0. 索引代际与中断恢复元数据表
CREATE TABLE IF NOT EXISTS index_meta (
    key             TEXT PRIMARY KEY,             -- generation_id | rebuild_state | schema_version | updated_at
    value           TEXT NOT NULL
);

-- 1. 文档级结构化元数据表（支撑分类分层、状态与待审核过滤）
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
    update_state    TEXT NOT NULL DEFAULT 'synced', -- synced | needs_review（pending_merge 由本地 .proposed 判定）
    source_id       TEXT NOT NULL,
    source_type     TEXT NOT NULL,
    source_key      TEXT NOT NULL,
    content_hash    TEXT NOT NULL,
    curated_notes   TEXT,
    llm_processing_state TEXT NOT NULL DEFAULT 'not_processed',
    base_fingerprint TEXT,                        -- 提交版基础内容指纹（由 doc.md 除去提炼章节后计算）
    source_file_path TEXT,                        -- 文档链接匹配使用的实际源文件相对路径
    markdown_links_json TEXT NOT NULL DEFAULT '[]',
    updated_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_docs_cat_scn ON docs_meta(category, scenario);
CREATE INDEX IF NOT EXISTS idx_docs_status ON docs_meta(status, update_state);
CREATE INDEX IF NOT EXISTS idx_docs_tag_type ON docs_meta(tag_type);
CREATE INDEX IF NOT EXISTS idx_docs_owner ON docs_meta(owner);
CREATE INDEX IF NOT EXISTS idx_docs_source ON docs_meta(source_id);

-- 2. 标签倒排索引表（合并 rule/ast/llm/curated 生效标签，支撑毫秒级按标签缩圈）
--    新增列 namespace/origin/confidence 由 db.migrate_index_db_in_tx 负责对旧库 ALTER TABLE；
--    新列上的索引也在迁移中创建，避免旧库在 executescript 阶段因缺列失败。
CREATE TABLE IF NOT EXISTS doc_tags (
    doc_id          TEXT NOT NULL,
    tag             TEXT NOT NULL,
    tag_lower       TEXT NOT NULL,
    is_curated      INTEGER NOT NULL DEFAULT 0,   -- 0=机生标签, 1=curated.extra_tags
    namespace       TEXT NOT NULL DEFAULT 'topic', -- role | stage | ops | req | domain | tech | topic
    origin          TEXT NOT NULL DEFAULT 'rule',  -- rule | ast | llm | curated
    confidence      REAL,
    PRIMARY KEY (doc_id, tag_lower)
);

CREATE INDEX IF NOT EXISTS idx_doc_tags_lower ON doc_tags(tag_lower);

-- 2.1 符号级标签倒排表（CodeGraph AST 派生，聚合到所属代码文档）
CREATE TABLE IF NOT EXISTS symbol_tags (
    symbol_id       TEXT NOT NULL,
    tag             TEXT NOT NULL,
    tag_lower       TEXT NOT NULL,
    namespace       TEXT NOT NULL DEFAULT 'topic',
    origin          TEXT NOT NULL DEFAULT 'ast',
    PRIMARY KEY (symbol_id, tag_lower)
);

CREATE INDEX IF NOT EXISTS idx_symbol_tags_lower ON symbol_tags(tag_lower);

-- 3. 技术标识符精确索引表（精确/前缀命中错误码 ORA-01555、配置键 AUTH_CLOCK_SKEW_SEC、schema.table 等）
CREATE TABLE IF NOT EXISTS doc_entities (
    doc_id          TEXT NOT NULL,
    entity          TEXT NOT NULL,
    entity_lower    TEXT NOT NULL,
    entity_kind     TEXT,                         -- error_code | config_key | table | api | symbol | other
    PRIMARY KEY (doc_id, entity)
);

CREATE INDEX IF NOT EXISTS idx_doc_entities_lower ON doc_entities(entity_lower);

-- 4. 文档关联图边表（包括元数据关系和可解析的正文链接）
CREATE TABLE IF NOT EXISTS doc_relations (
    source_doc_id   TEXT NOT NULL,
    relation_type   TEXT NOT NULL,
    target_doc_id   TEXT NOT NULL,
    note            TEXT,
    status          TEXT NOT NULL DEFAULT 'confirmed', -- confirmed | draft | resolved
    origin          TEXT NOT NULL DEFAULT 'metadata',  -- metadata | markdown
    PRIMARY KEY (source_doc_id, relation_type, target_doc_id)
);

CREATE INDEX IF NOT EXISTS idx_rel_target ON doc_relations(target_doc_id);

-- Unified knowledge graph projection (derived from kb/docs, code_edges, and .kb-cli/edge-reviews.json).
CREATE TABLE IF NOT EXISTS graph_nodes (
    node_id          TEXT PRIMARY KEY,
    node_type        TEXT NOT NULL,
    content_revision TEXT,
    content_json     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS graph_edges (
    edge_id          TEXT PRIMARY KEY,
    source_node_id   TEXT NOT NULL,
    predicate        TEXT NOT NULL,
    target_node_id   TEXT NOT NULL,
    resolution_state TEXT NOT NULL,
    review_state     TEXT NOT NULL,
    effective_state  TEXT NOT NULL,
    origins_json     TEXT NOT NULL DEFAULT '[]',
    updated_at       TEXT,
    edge_json        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_graph_edges_source_type ON graph_edges(source_node_id, predicate, effective_state);
CREATE INDEX IF NOT EXISTS idx_graph_edges_target_type ON graph_edges(target_node_id, predicate, effective_state);
CREATE TABLE IF NOT EXISTS graph_evidence (
    evidence_id      TEXT PRIMARY KEY,
    edge_id          TEXT NOT NULL,
    origin           TEXT NOT NULL,
    producer         TEXT NOT NULL,
    source_revision  TEXT,
    locator_json     TEXT NOT NULL,
    evidence_json    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_graph_evidence_edge ON graph_evidence(edge_id);
CREATE INDEX IF NOT EXISTS idx_graph_evidence_origin ON graph_evidence(origin);

-- 4.1 提炼引用反向依赖表（支撑参考文档变化时刷新直接依赖文档的提炼状态）
--     期望指纹来自 doc.meta.json 的 extraction.last_applied.references；行键为 (依赖方, 参考方)。
CREATE TABLE IF NOT EXISTS doc_reference_deps (
    dependent_doc_id TEXT NOT NULL,
    reference_doc_id TEXT NOT NULL,
    base_fingerprint TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (dependent_doc_id, reference_doc_id)
);

CREATE INDEX IF NOT EXISTS idx_doc_reference_deps_ref ON doc_reference_deps(reference_doc_id);

-- 5. CodeGraph：代码符号节点表（面向 code 类：Java / SQL / Shell / DB PKG\PRC）
CREATE TABLE IF NOT EXISTS code_symbols (
    symbol_id       TEXT PRIMARY KEY,             -- 含签名防重载冲突: <repo_id>::<qualified_name>(<param_types>)
    doc_id          TEXT,                         -- 关联的知识库 doc_id（如有）
    repo_id         TEXT NOT NULL,
    commit_sha      TEXT NOT NULL,                -- 抽取该符号时对应的 Git Commit SHA
    file_path       TEXT NOT NULL,
    lang            TEXT NOT NULL,                -- java | sql | shell | plsql
    kind            TEXT NOT NULL,                -- class | interface | method | function | procedure | package | table | script
    name            TEXT NOT NULL,
    qualified_name  TEXT NOT NULL,
    signature       TEXT,
    start_line      INTEGER NOT NULL,
    end_line        INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_code_symbols_name ON code_symbols(name);
CREATE INDEX IF NOT EXISTS idx_code_symbols_qname ON code_symbols(qualified_name);
CREATE INDEX IF NOT EXISTS idx_code_symbols_doc ON code_symbols(doc_id);
CREATE INDEX IF NOT EXISTS idx_code_symbols_file ON code_symbols(repo_id, file_path);

-- 6. CodeGraph：代码调用与引用关系边表（支撑调用链、表读写、配置引用追踪）
CREATE TABLE IF NOT EXISTS code_edges (
    source_symbol_id  TEXT NOT NULL,
    edge_type         TEXT NOT NULL,              -- calls | implements | extends | imports | reads_table | writes_table | uses_config
    target_symbol_id  TEXT,                       -- 静态解析命中库内符号时填写；未解析时为空
    target_name       TEXT NOT NULL,              -- 被调用方法名、表名或配置键名
    resolution_status TEXT NOT NULL DEFAULT 'resolved', -- resolved | unresolved（未解析边仅作线索）
    commit_sha        TEXT NOT NULL,              -- 对应 Git Commit SHA
    file_path         TEXT NOT NULL,
    line_no           INTEGER NOT NULL,
    col_no            INTEGER NOT NULL DEFAULT 0, -- AST 列号，区分同一行内对同名重载的多次调用
    PRIMARY KEY (source_symbol_id, edge_type, target_name, line_no, col_no)
);

CREATE INDEX IF NOT EXISTS idx_code_edges_target_id ON code_edges(target_symbol_id);
CREATE INDEX IF NOT EXISTS idx_code_edges_target_name ON code_edges(target_name);
