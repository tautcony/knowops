---
name: gov-sync
description: >-
  用于注册 Git / 本地目录数据源、查看来源状态和执行同步。用户要求 source 或 sync 操作时使用；工作区须已初始化。不用于解析、规范化、元数据治理或索引构建。不得写入明文凭据。
allowed-tools: Bash(kb-cli:*)
version: 1.0.0
---


# gov-sync: 数据源注册与增量同步

通过确定性 `kb-cli` 命令管理数据源注册与增量同步状态（`kb/sources/registry.yaml` 与 `kb/sources/sync-state.json`）。

## 作业流程与输入

```bash
# 1. 查看已注册数据源与水位
kb-cli source list --json
kb-cli source status [--source <source_id>] --json

# 2. 注册 Git 或本地目录数据源
kb-cli source add --id <source_id> --type git --url <repo_url> [--branch main] [--auth-env <ENV_VAR>] [--sparse-path <path>] --json
kb-cli source add --id <source_id> --type local_dir --path <dir_path> [--category <cat>] [--scenario <scn>] [--owner <owner>] [--glob "**/*"] --json

# 3. 执行增量或全量同步
kb-cli sync --repo <source_id> --json
kb-cli sync --source <source_id> --json
kb-cli sync --all [--ref <git_ref>] [--full] --json
```

## 数据来源、校验与禁止事项

1. **双水位追踪**：`sync-state.json` 维护 `fetched_commit_sha` 与 `processed_commit_sha`。
2. **断点恢复优先**：`pending`、`committing`、`failed` 任务在下次同步/流水线运行时优先恢复，不被哈希跳过。
3. **非阻断与阻断**：
   - `unsupported` 文件记录到同步报告与 `degraded_sources`，**不阻断** `processed_commit_sha` 推进。
   - `failed` 文件**阻断** `processed_commit_sha` 推进，需排查后重跑。
4. **文件名归一冲突**：非 Git 目录若多个带版本/日期后缀的文件归一到同一 `source_key`，默认触发 `SOURCE_KEY_CONFLICT` 报错，需人工清理或调整命名后重试。

## 输出契约与异常处理

| 退出码 | 含义 | 处理建议 |
| --- | --- | --- |
| `0` | 成功 (`ok: true`) | 检查 `data.total_queued` 与 `data.unsupported`，进入 `gov-ingest`。 |
| `1` | 运行/配置错误 (`EXIT_ERROR`) | 检查 `errors[].code`：`LOCAL_DIR_NOT_FOUND` 检查路径；`GIT_ERROR` 检查仓库 URL/分支/`--auth-env`；`INVALID_REGISTRY` 检查 `kb/sources/registry.yaml`。 |
