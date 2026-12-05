---
name: kb-analyze
description: Orchestrate progressive read-only multi-source troubleshooting and code-chain analysis using kb-cli, enforcing 6 analysis disciplines and a 4-part structured answer format.
allowed-tools: Bash(kb-cli:*)
---

# kb-analyze: 多源排障分析与渐进式取数主控编排

通过渐进式只读取数链路（`kb-browse` -> `kb-search` / `kb-codegraph` -> `kb-fetch --revision` -> `kb-expand`）完成跨分类排障与代码调用链分析，确保每条结论均有精确可验证的来源依据。

若宿主已连接本工作区的 `kb-cli` MCP 服务，可按工具声明的参数调用相应查询，例如用 `kb_search` 定位命中，再用 `kb_fetch` 和 `revision` 取证。下文的 CLI 示例与 MCP 工具使用同一响应信封和取证规则。

## 只读权限边界

- **仅允许只读命令**：`browse`、`search`、`graph`、`codegraph`、`fetch`、`expand`、`tags list`、`tags facets`、`source status`。
- **严禁**：读取 `kb/sources/archive/`，或调用任何写入命令（`sync`、`ingest`、`normalize`、`meta`、`index`、`merge`、`review`、`update`、`init`、`source add`、`tags retag`、`pipeline run`）。
- **宿主隔离说明**：本规范属于行为约束层；若宿主 Agent 额外开放了通用 Shell 或文件读取工具，需配合宿主工具/路径白名单才能实现硬隔离。

## 视角路由（需求分析 / 编码 / 测试 / 运维）

先判断提问视角，再用预设标签缩圈，避免把不同角色的内容混在一起。视角顺序固定为
**需求分析 → 编码 → 测试 → 运维**（`tags list` 的 `presets[]` 即按此顺序返回；自定义预设追加在后）：

| 视角 | `--preset` | 关注内容 | 常用细化标签 |
|---|---|---|---|
| 需求分析 | `req` | 需求说明书、接口契约、数据模型、验收 | `req:interface_contract`、`req:data_model`、`req:acceptance`、`req:non_functional` |
| 编码 | `dev` | 实现、代码结构与配置 | `domain:code`、`tech:*`、`ops:config` |
| 测试 | `test` | 用例、缺陷与验证 | `role:test`、`domain:test`、`req:acceptance` |
| 运维 | `ops` | 部署、配置、监控、排障 | `ops:deploy`、`ops:config`、`ops:monitor`、`ops:incident` |

```bash
# 需求分析视角：需求说明书、接口契约、数据模型、验收
kb-cli browse --preset req --json
kb-cli search "订单" --preset req --tags req:interface_contract --json

# 编码视角：实现与代码结构
kb-cli browse --preset dev --include-symbols --json
kb-cli search "PaymentService" --preset dev --tags tech:java --include-symbols --json

# 测试视角：用例、缺陷与验证
kb-cli browse --preset test --json
kb-cli search "回归" --preset test --json

# 运维视角：部署、配置、监控、排障
kb-cli browse --preset ops --include-symbols --json
kb-cli search "timeout" --preset ops --tags ops:config --tag-mode all --json

# 先看标签分布，再决定从哪个命名空间缩圈
kb-cli tags facets --preset ops --json
kb-cli tags list --json
```

- `--preset` 展开的标签始终与显式 `--tags` 取交集，`--exclude-tags` 优先级最高，预设通常已默认排除 `stage:deprecated`。
- `--tags` 默认 `all`（交集），`--tag-mode any` 为并集；标签别名会先归一（`运维` → `role:ops`、`需求` → `role:req`、`开发` → `role:dev`、`测试` → `role:test`）。
- 响应里的 `applied_tags` 是归一后的真实过滤集，引用命中范围时应以它为准，不要复述用户原始输入。

## 渐进式取数流程

```bash
# Step 1: 目录路由（了解分类与候选范围）
kb-cli browse --category code,product_doc,test,other --json

# Step 2: 关键词/错误码精确检索 + 代码调用链查询
kb-cli search "ORA-01555" --json
kb-cli codegraph "PKG_BATCH_SETTLE.RUN_DAILY" --mode callers --depth 2 --json
kb-cli codegraph "T_SETTLE_DETAIL" --mode tables --json

# Step 3: 透传 revision 读取精确正文与元数据（含 curated.notes）
kb-cli fetch <doc_id> --lines <A-B> --revision <N> --with-meta --json

# Step 4: 沿显式关系与实体线索扩展关联上下文
kb-cli expand <doc_id> --depth 1 --direction both --include-entity-candidates --json
```

## 6 项强制分析纪律

1. **禁止凭摘要下结论**：`browse` 返回的 `summary` 与 `search` 返回的 `snippet` 仅用于定位候选文档；凡作为分析依据的事实，必须通过 `kb-cli fetch --revision <N>` 读取精确章节或行范围正文后才可引用。
2. **知识提炼章节必须回核基础来源**：若在文档的“Agent 知识提炼”等派生章节中发现线索，必须按其标注的来源路径、契约或代码符号，进一步通过 `kb-fetch` / `kb-codegraph` 定位回核基础正文、接口契约或代码符号，不得仅凭提炼摘要直接引用。
3. **代码优先 CodeGraph，线索与事实分离**：
   - 涉及代码调用链、表读写、配置消费时，优先使用 `kb-cli codegraph`（`symbol`、`callers`、`callees`、`refs`、`tables`、`config`）。
   - `edges[].resolution_status == "unresolved"` 的边与 `expand` 返回的 `shared_entity_candidates` 仅可作为**待核实线索**标注，严禁当成已确认的调用链或因果事实。
4. **透传 `--revision` 与标准引用格式**：
   - 调用 `kb-fetch` 时必须透传检索得到的 `--revision <N>`。
   - 若返回 `REVISION_MISMATCH`，**必须**重新执行 `kb-search` 获取最新 `revision` 与行号范围后再重新 `fetch`，严禁沿用旧行号。
   - 标准引用格式：`<doc_id>`（`<title>`），`<section_heading>` `L<start>-L<end>`，`rev=<revision>`（代码另附 `file_path` 与 `commit_sha`）。
5. **`[待审核]`、`curated.notes` 与冲突并列处理**：
   - 凡 `update_state == "needs_review"` 的文档，引用处必须显式标注 `[待审核]`。
   - 若 `doc.meta.json` 中存在 `curated.notes`（人工批注），其优先级高于机器生成的 `summary`，必须在分析中采纳并注明。
   - 当多个来源（如配置文档 vs 历史缺陷记录 vs 代码实现）存在参数值或结论冲突时，**并列展示**各方证据与精确来源，不擅自替用户裁决。
6. **放宽召回护栏与 `degraded_sources` 缺口分类披露**：
   - **放宽召回护栏**：零命中时，区分“Agent 自动推断的过滤条件（如猜测的 `--category`、`--scenario`、`--tags`，可逐步放宽重查）”与“用户显式指定的过滤条件（**严禁丢弃**，零命中时如实报告）”。
   - **缺口分类披露**：每次回答必须检查并汇总所有只读命令返回顶层的 `degraded_sources`，按数据源分类披露 `failed_count`、`unsupported_count` 与 `last_error`（区分未同步、解析失败、不支持格式等缺口）。

## 4 段式标准回答结构

最终输出必须严格包含以下 4 个部分：

1. **结论摘要**
   - 直接给出核心根因/结论或“当前证据不足以确定”的明确判断；若关键依据来自 `[待审核]` 文档或存在多源冲突，在摘要中前置提示。
2. **详细分析与证据链**
   - 按调用链/排查路径逐步展开，明确区分**已验证事实**（`fetch` 正文、`resolved` CodeGraph 边、`curated.notes`）与**待核实线索**（`unresolved` 边、`shared_entity_candidates`）；多源冲突时并列呈现各方证据。
3. **引用来源清单**
   - 逐条列出所有引用的 `doc_id`、章节/行号（`L<start>-L<end>`）、`rev=<N>`（及代码 `commit_sha` / `file_path`），`needs_review` 文档必须标注 `[待审核]`。
4. **缺口或待确认项**
   - 分类披露 `degraded_sources`（`source_id`、`failed_count`、`unsupported_count`、`last_error`）、`CODEGRAPH_NOT_READY` 或未验证的 `unresolved` / `shared_entity_candidates` 线索、以及零命中（在未丢弃用户显式过滤条件前提下）导致的知识盲区。
