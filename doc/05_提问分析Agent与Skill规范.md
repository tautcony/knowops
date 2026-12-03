# 05. 提问分析 Agent 与 Skill 组规范

> 所有确定性脚本已统一收口至 **`kb-cli`**，因此 `skills/` 下的每个 Skill 都保持为极简、清晰的规则与编排层（`SKILL.md`），可直接被 Antigravity、Claude Code、Codex 或自定义 CLI Agent 加载使用。

---

## 1. Part 1：数据治理 Skill 组（`skills/governance/`）

| Skill | 核心规则职责 | 底层调用命令 |
|---|---|---|
| **`gov-sync`** | 确认同步范围（单仓/全量/指定 Tag），识别变更文件并汇总增量清单 | `kb-cli sync --all --json` |
| **`gov-ingest`** | 校验文件是否命中 6 大类 25 场景解析器；对架构图等非纯文本调用多模态提取结构化说明；核查脱敏结果 | `kb-cli ingest --changed --json` |
| **`gov-normalize`** | 依据 `rules/templates/` 与场景规范，指导 LLM 将非结构化原始文本规整为标准 `doc.md`（不破坏人工锁） | `kb-cli normalize --changed --json` |
| **`gov-meta`** | 依据 `rules/taxonomy.yaml` 受控词表抽取摘要、标签、实体与跨类关系（`implements`、`uses_config`、`causes` 等），严禁覆盖 `curated` | `kb-cli meta --changed --json` |
| **`gov-validate`** | 执行质量门禁，对报错项给出具体修复建议（缺字段、断链、敏感词残留） | `kb-cli validate --strict --json` |
| **`gov-index`** | 校验通过后增量刷新本地索引，确保管理端与 Agent 立即可查 | `kb-cli index --json` |

---

## 2. Part 2：提问分析 Agent Skill 组（`skills/agent/`）

### 2.1 五步渐进式取数与分析流程

避免把整库文档塞入上下文，强制遵循“先粗筛 → 再精查 → 按需拉片段 → 跨类扩展 → 核验作答”：

```text
用户提问（例："批量跑批失败报 ORA-01555，涉及哪些 PKG、批量接口、配置和历史生产问题？"）
  │
  ├─ Step 1: kb-browse  ──▶ kb-cli browse --category code,product_doc,log,test,other --json
  │                         扫描 catalog.json，锁定相关大类与候选 doc_id
  ├─ Step 2: kb-search  ──▶ kb-cli search "ORA-01555" --category code,log,test --top-k 10 --json
  │                         定位具体命中的文档、章节锚点与行号区间
  ├─ Step 3: kb-fetch   ──▶ kb-cli fetch <doc_id> --lines <start>-<end> --with-meta --json
  │                         仅读取命中的原文片段 + curated.notes
  ├─ Step 4: kb-expand  ──▶ kb-cli expand <doc_id> --depth 1 --json
  │                         沿 relations / entities 展开关联的批量接口、配置项与历史生产问题
  └─ Step 5: kb-analyze ──▶ 综合多源证据，输出带精确引用的分析结论与证据缺口说明
```

### 2.2 各 Agent Skill 职责定义

| Skill | 触发时机 | 标准调用 |
|---|---|---|
| **`kb-browse`** | 面对宽泛/探索性问题，先摸清知识库覆盖哪些大类与文档 | `kb-cli browse --category <cat> --scenario <sc> --status published --json` |
| **`kb-search`** | 已知具体错误码、接口名、表名、配置项或业务关键词 | `kb-cli search "<query>" --category <c1,c2> --top-k 10 --json` |
| **`kb-fetch`** | 已锁定候选 `doc_id` 与章节/行号，拉取精确原文进行核验 | `kb-cli fetch <doc_id> --section "<anchor>" --with-meta --json` |
| **`kb-expand`** | 单篇文档信息不足，需要跨类追查上下游依赖（代码 ↔ 接口 ↔ 配置 ↔ 生产问题） | `kb-cli expand <doc_id> --depth 1 --direction both --json` |
| **`kb-analyze`** | 最终综合分析与回答生成（主控编排 Skill） | 编排调用上述 4 个 Skill |

---

## 3. `kb-analyze` 强制分析纪律（写入 `SKILL.md`）

1. **禁止凭摘要下结论**：`catalog.json` 中的 `summary` 仅用于路由；凡涉及具体参数、逻辑、错误码、处置步骤的结论，必须经 `kb-cli fetch` 读取原文核验。
2. **强制精确引用**：每条关键结论后必须附带来源链接：
   - 标准格式：`[<doc_id>#<章节>](kb/docs/<category>/<scenario>/<doc_id>/doc.md#L<start>-L<end>)`
   - 若来源于 Git 仓，补充标注 `repo + file_path + commit_sha`（便于开发直接定位代码行）。
3. **优先采信人工修订与已发布状态**：
   - 默认只检索 `status=published`（排除 `deprecated`）；
   - 当 `doc.meta.json` 包含 `curated.notes` 时，必须将其作为高优先级补充依据。
4. **冲突与缺口透明披露**：
   - 多篇文档结论不一致时，明确并列展示冲突文档、状态及 `revision`/更新时间，不擅自掩盖；
   - 检索不到依据时，明确说明“知识库当前未覆盖该问题”，列出已检索的大类/关键词及可能缺失的数据源类别，**严禁编造**。
5. **标准回答结构**：
   - **结论摘要**（直接回答核心问题）
   - **详细分析与证据链**（按因果或跨类维度展开，逐条附带精确引用）
   - **引用来源清单**（汇总涉及的 `doc_id`、类别、版本/Commit）
   - **缺口或待确认项**（如有）
