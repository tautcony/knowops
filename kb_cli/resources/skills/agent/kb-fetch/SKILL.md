---
name: kb-fetch
description: Fetch exact sections or line ranges from doc.md with optimistic --revision verification via kb-cli fetch in strict read-only mode.
allowed-tools: Bash(kb-cli:*)
---

# kb-fetch: 只读精确正文取数与版本乐观锁校验

通过 `kb-cli fetch` 在共享读锁（`LOCK_SH`）下读取指定文档的精确章节（`--section`）或行范围（`--lines A-B`），并通过 `--revision` 校验确保引用行号与当前文档版本一致。

## 只读权限边界

- **仅允许只读命令**：`browse`、`search`、`graph`、`codegraph`、`fetch`、`expand`、`source status`。
- **严禁**：读取 `kb/sources/archive/`，或调用任何写入命令（`sync`、`ingest`、`normalize`、`meta`、`index`、`merge`、`review`、`update`、`init`、`source add`、`pipeline run`）。

## 命令示例

```bash
# 按行范围读取并透传检索阶段拿到的 revision
kb-cli fetch <doc_id> --lines 10-45 --revision 2 --json

# 按章节锚点或标题读取，并附带完整元数据（含 curated.notes）
kb-cli fetch <doc_id> --section "#troubleshooting" --revision 2 --with-meta --json

# 显式包含或排除 needs_review 文档
kb-cli fetch <doc_id> --lines 1-30 --revision 3 --include-needs-review --json
```

## `--revision` 透传与冲突处理规则

1. **强制透传 `--revision`**：凡是从 `kb-search` 或 `kb-browse` 获得的 `revision`，调用 `kb-fetch` 时**必须**传入 `--revision <N>`。
2. **处理 `REVISION_MISMATCH`**：若 `kb-fetch` 返回错误码 `REVISION_MISMATCH`（附带 `details.current_revision`），说明文档刚被更新，行号可能已漂移：
   - **严禁**沿用旧行号引用；
   - 必须重新执行 `kb-search`（或读取新章节结构）获取最新 `revision` 与行号范围，再以新 `--revision` 重新 `kb-fetch`。
3. **`curated` 与 `needs_review` 检查**：需要核对人工批注或确认是否处于 `needs_review` 时，传入 `--with-meta` 检查 `data.update_state` 与 `data.meta.curated.notes`。
