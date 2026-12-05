# 05. 提问分析 Agent 与 Skill 组规范

> 治理和查询 Skill 通过 `SKILL.md` 编排 `kb-cli` 命令，可由 Antigravity、Claude Code、Codex 或自定义 CLI Agent 加载。内置查询和提炼 Skill 统一在 `kb_cli/resources/skills/` 维护。

---

## 1. Part 1：数据治理 Skill 组（`skills/governance/`）

| Skill | 核心规则职责 | 底层调用命令 |
|---|---|---|
| **`gov-sync`** | 确认同步范围（单仓/全量/指定 Tag），识别变更与未完成重试项并汇总清单 | `kb-cli source list/status --json`、`kb-cli source add ... --json`、`kb-cli sync [--repo\|--source\|--all] [--ref] [--full] --json` |
| **`gov-ingest`** | 根据知识类型的路由按格式分发解析、执行前置脱敏并按配置抽取 CodeGraph；未支持格式记入 `unsupported` | `kb-cli ingest --changed --json` |
| **`gov-normalize`** | 依据 `rules/templates/` 以确定性规则规整标准 `doc.md`，遵循人工锁 | `kb-cli normalize --changed --json` |
| **`gov-meta`** | 提取行号、哈希、Git 坐标与 CodeGraph 实体，保留 `curated` | `kb-cli meta --changed --json` |
| **`gov-validate`** | 执行质量门禁（Schema、taxonomy 组合、断链、脱敏漏检），对报错项给出修复建议 | `kb-cli validate --strict --json` |
| **`gov-index`** | 校验通过后在 SQLite 单事务内刷新索引与 CodeGraph 并导出 `catalog.json` | `kb-cli index --json` |

文档知识提炼按所属类型绑定的配置或发起时显式选择的配置加载 Skill 组合。工作区可在 `skills/extraction/` 自定义提炼 Skill，Worker 将选中的 Skill 随启动提示词注入 CLI Agent。治理命令默认做确定性入库，用户可通过 `kb-cli extract submit` 发起提炼。`kb-cli pipeline run --with-llm` 会在入库后自动发起这项功能。详见[知识提炼配置与执行契约](./06_文档Agent知识提炼与任务队列设计.md#2-提炼配置与-cli-agent)。

---

## 2. Part 2：提问分析 Agent Skill 组（`skills/agent/`）

`skills/agent/` 链接到 `kb_cli/resources/skills/agent/`。`kb-cli init` 和 `kb-cli skills update` 从该内置目录发布技能。

> **只读权限边界**：Part 2 问答 Skill 仅允许调用只读命令（`browse`、`search`、`codegraph`、`fetch`、`expand`、`tags list`、`tags facets` 以及只读状态查询 `source status`），严禁读取 `kb/sources/archive/` 原始未脱敏件或调用任何治理写入命令（`init`、`sync`、`ingest`、`normalize`、`meta`、`index`、`merge`、`review`、`update`、`tags retag`、`extract`、`pipeline run`）。（注：`SKILL.md` 属于 Agent 行为规范；若宿主环境开放了通用 Shell/文件工具，硬权限隔离需由宿主工具/路径白名单配合。）

### 2.1 渐进式取数与双引擎分析流程

避免把整库文档塞入上下文，强制遵循“目录路由 → 文档检索 / 代码 CodeGraph 检索 → 带版本校验拉取原文 → 跨类扩展 → 核验作答”：

```text
用户提问（例："批量跑批失败报 ORA-01555，涉及哪些 PKG、Java 调用链、批量接口、配置和历史生产问题？"）
  │
  ├─ Step 1: kb-browse     ──▶ kb-cli browse --category code,product_doc,log,test,other --tags <t1,t2> --json
  │                            充分利用分类分层、tag_type 与标签先锁定候选大类与 doc_id
  ├─ Step 2a: kb-search    ──▶ kb-cli search "ORA-01555" --category product_doc,log,test,other --top-k 10 --json
  │                            先按分类/标签/实体/关联缩圈，再对候选 doc.md 直接 rg 命中精确行号与章节
  ├─ Step 2b: kb-codegraph ──▶ kb-cli codegraph "PKG_BATCH_SETTLE" --mode callers --depth 2 --json
  │                            对 code 类（Java/SQL/Shell/PKG、JS/TS/Vue/Python）通过 CodeGraph 追查符号定义、调用链、表读写与配置引用
  ├─ Step 3: kb-fetch      ──▶ kb-cli fetch <doc_id> --lines <start>-<end> --revision <rev> --with-meta --json
  │                            读取最新原文片段 + curated.notes；若返回 REVISION_MISMATCH 则重查最新行号
  ├─ Step 4: kb-expand     ──▶ kb-cli expand <doc_id> --depth 1 --json
  │                            沿显式 relations 展开上下游（共享实体候选仅作线索，不当直接因果证据）
  └─ Step 5: kb-analyze    ──▶ 综合多源证据，输出带精确引用的分析结论（标明待审核状态与缺口原因）
```

### 2.2 各 Agent Skill 职责定义

| Skill | 触发时机 | 标准调用 |
|---|---|---|
| **`kb-browse`** | 面对宽泛/探索性问题，先用分类分层与标签体系摸清覆盖范围与候选文档 | `kb-cli browse --category <c1,c2> --scenario <s1,s2> --tags <t1,t2> --status published --json` |
| **`kb-search`** | 充分利用分类、标签、实体与关联邻域缩圈后，直接对候选 `doc.md` 定向 `rg` 检索（支持任意长度中文词、错误码、配置键与正则） | `kb-cli search "<query>" --category <c1,c2> --tags <t1,t2> --top-k 10 --json` |
| **`kb-codegraph`** | 涉及代码实现（Java/SQL/Shell/PKG\PRC、JavaScript/TypeScript、Vue、Python）、方法调用链、表读写或配置引用时**优先使用** | `kb-cli codegraph "<symbol>" --mode symbol\|callers\|callees\|refs\|tables\|config --depth 2 --json` |
| **`kb-fetch`** | 已锁定候选 `doc_id` 与章节/行号，拉取最新原文核验（透传 `revision` 防并发错行） | `kb-cli fetch <doc_id> --section "<anchor>" --revision <rev> --with-meta --json` |
| **`kb-expand`** | 单篇文档信息不足，需要跨类追查上下游依赖（代码 ↔ 接口 ↔ 配置 ↔ 生产问题） | `kb-cli expand <doc_id> --depth 1 --direction both --json` |
| **`kb-analyze`** | 最终综合分析与回答生成（主控编排 Skill） | 编排调用上述 5 个只读 Skill |

### 2.3 只读 MCP 通道

除 `SKILL.md` 外，同一组只读查询可通过 `kb-cli --root <workspace> mcp` 以 MCP 工具形式暴露给宿主（需要安装 `mcp` 可选依赖）。工具名为 `kb_` 加命令路径（`kb_browse`、`kb_search`、`kb_codegraph`、`kb_fetch`、`kb_expand`、`kb_tags_list`、`kb_tags_facets`、`kb_source_status`），参数从 CLI 声明生成，返回同一份 JSON 信封。MCP 通道与 Skill 共用相同的只读边界，不提供治理写入能力。

---

## 3. `kb-analyze` 强制分析纪律（写入 `SKILL.md`）

1. **禁止凭摘要下结论**：`browse` 返回的 `summary` 仅用于路由；凡涉及具体参数、逻辑、错误码、处置步骤的结论，必须经 `kb-cli fetch` 或 `kb-cli codegraph` 核验最新原文/符号定义。
   - Agent 知识提炼章节可用于发现证据。引用其中的事实时，按标注的来源定位回核基础正文、契约或代码符号。冲突和待确认项按其状态披露。
2. **代码问题优先走 CodeGraph**：涉及类/方法/存储过程调用链、表读写或配置消费关系时，必须通过 `kb-cli codegraph` 获取结构化边证据，禁止仅凭全文关键词猜测调用关系；对 `resolution_status=unresolved` 的边，只能作为待核验线索，不得直接断言为已证实调用。
3. **强制精确引用与并发一致性**：
   - `search → fetch` 必须透传 `revision`；若因并发更新返回 `REVISION_MISMATCH`，须重新检索最新位置后再作答，确保引用始终指向最新文档。
   - 标准格式：`[<doc_id>@rev<N>#<章节>](kb/docs/<category>/<scenario>/<doc_id>/doc.md#L<start>-L<end>)`
   - 若来源于 Git 仓或 CodeGraph，补充标注 `repo + file_path + symbol/行号 + commit_sha`。
4. **待审核状态与人工修订透明处理**：
   - 默认检索 `status=published`（排除 `deprecated`），是否包含 `update_state=needs_review`（待审核）遵循 `kb-cli.yaml` 的 `search.include_needs_review` 配置（默认 `true`）；
   - 若引用的文档处于 `update_state=needs_review`，必须在引用处显式标注 **`[待审核]`**；
   - 当 `doc.meta.json` 包含 `curated.notes` 时，将其作为高优先级补充依据；`expand` 返回的 `shared_entity_candidates` 仅作为进一步核验线索，不得直接当作因果结论。
5. **冲突、放宽召回与缺口分类披露**：
   - 自动缩圈（Agent 自行推断的 `--category`/`--tags`）零命中时，可放宽为全库检索重试；但**用户显式指定的过滤条件不得擅自丢弃**；
   - 多篇文档结论不一致时，并列展示冲突文档、状态、`update_state` 及 `revision`/更新时间，不擅自掩盖；
   - 零命中或证据不足时，必须检查响应中的 `degraded_sources`（或调用只读 `kb-cli source status --json`），明确区分原因：**知识库无匹配** / **相关数据源同步或解析失败** / **文件格式未支持或索引/CodeGraph 未就绪**，列出已检索范围，**严禁编造**。
6. **标准回答结构**：
   - **结论摘要**（直接回答核心问题）
   - **详细分析与证据链**（按因果或跨类维度展开，逐条附带精确引用；待审核文档标注 `[待审核]`）
   - **引用来源清单**（汇总涉及的 `doc_id@rev`、类别、CodeGraph 符号/Commit）
   - **缺口或待确认项**（如有）
