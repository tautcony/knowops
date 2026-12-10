# 06. 文档 Agent 知识提炼与任务队列设计

## 1. 提炼目标与入口

确定性治理先完成解析、脱敏、标准化、校验和索引。入库后的文档可以独立检索，也可以交给配置的 CLI Agent 提炼业务规则、约束、冲突与待确认项。以报销需求为例，Agent 可结合业务材料、接口契约和已有测试，提取审批条件与边界，区分材料明确的规则和已有实现证据的规则。新增知识进入标准文档的可检索章节，供后续检索定位和原文核验。

**Agent 知识提炼默认不执行。** 入库后，用户可通过 `kb-cli extract submit` 或 `kb-cli web` 手动发起；运行 `kb-cli pipeline run --with-llm` 时，系统在确定性治理成功入库后自动发起同一项功能。手动和自动触发均由 Worker 异步执行。

自动触发处理本次选定数据源范围内尚未提炼或提炼过期的可用版本，包括前次仅做了确定性入库的文档。本次变更仍在待合并、校验失败或索引未就绪时，等待该版本正式入库。对相同输入和配置的重复触发复用已有活动任务。普通提交在结果仍有效且采用的 profile ID 和版本均匹配时返回 `already_current`。同一输入和配置的失败任务由用户重试，已提炼文档可显式重新提炼。命令返回任务 ID 或逐篇跳过原因，确定性入库结果和同步水位随其自身流程推进。

## 2. 提炼配置与 CLI Agent

### 2.1 配置文件与网页

`kb-cli.yaml` 保存工作区的命名提炼配置（profile）。每个配置定义 **启动提示词、按顺序加载的 Skill、Agent 适配器与模型、超时及重试次数**。`rules/taxonomy.yaml` 可为每个知识类型绑定一个 `extraction_profile`。多种源文件格式进入同一知识类型后，使用该类型绑定的提炼配置。多个类型也可复用同一个配置。配置示例见 [CLI 与 Web 设计](./04_kb-cli命令行与Web管理端设计.md#21-工作区配置kb-cliyaml)。

任务优先采用发起时显式选择的配置，其次采用所属知识类型的绑定。一次自动触发包含多种类型时，逐篇解析绑定。类型未绑定且发起时也未选配置时，自动触发报告 `no_profile` 并跳过该文档，手动触发提示先选择配置。

- 启动提示词可直接编辑。平台为每次调用提供文档输入、证据清单及结果契约，配置的提示词定义提炼目标和输出侧重点。
- 内置 Skill 在 `kb_cli/resources/skills/extraction/` 维护。工作区可在 `skills/extraction/<skill_id>/SKILL.md` 自定义技能并覆盖同名内置技能。配置按 Skill ID 选择并排序，服务端将选中的 Skill 及其目录内的依赖文件纳入快照。
- `extract-project-knowledge` 从文档提取业务规则和接口契约，从任务提供的源码快照提取可追溯的实现行为。`verify-source-evidence` 回查证据位置，检查证据是否支持条目，以及冲突双方是否在描述同一适用情形。任务附带校验脚本时，可以用它检查候选格式和引用位置。
- 网页的知识提炼表单可新建和编辑命名配置，调整启动提示词、Skill 组合、模型和运行参数，并显示引用它的知识类型。表单读取并写回 `kb-cli.yaml`，类型绑定表单写回 `rules/taxonomy.yaml`。保存校验与生效机制见 [配置中心与生效机制](./04_kb-cli命令行与Web管理端设计.md#5-配置中心与生效机制)。
- 新任务从磁盘读取已保存的配置，将提示词、Skill 文件与依赖、Agent 配置和输入证据固定为快照，并记录内容指纹 `profile_version`。已经入队或运行的任务继续使用各自的快照。

### 2.2 Agent 执行与权限

适配器提供 **ACP（默认，`agent: acp`）**、**Pi CLI（`agent: pi`）** 与 **iCode CLI（`agent: icode`）** 三种实现，由 `kb-cli.yaml` 的 profile 选择，`agent_bin` 可覆盖可执行文件。ACP 以 JSON-RPC 启动 Agent，经 `session/new` 建立会话，按能力协商设置 provider/model 与思考强度，显式传入快照中的启动提示词与 Skill；Pi 以非交互模式启动，例如以 `pi -p --mode json --no-session --skill <快照中的SKILL.md>` 为调用骨架，补充目标模型和输入。iCode 走其无头 CLI 形态 `icode run -a <agent_profile> [-m <模型档案>] -C <快照目录> -t agent-prompt.txt -q --json`：`agent_profile` 对应 iCode 的 Agent 档案（默认 `Code`），`model` 需填 iCode `model list` 中的档案 id/名称（留空则用其当前激活档案），工作目录固定为任务快照，因此 `.agents/skills/` 与 `inputs/` 由 iCode 原生发现，提示词经 `-t` 文件传入以规避 argv 长度限制；其结果取 `--json` 单行输出的 `result` 字段（或快照中的 `candidate.json`），`model_profile_not_found` / `agent_profile_not_found` 等错误映射为独立错误码。三种适配器都负责组装参数、启动进程、读取事件与最终结果、超时及终止进程树，并遵循同一个输入、事件和结果契约；接入其他 CLI Agent 时沿用该契约。凭据由 Worker 运行环境按适配器注入。

本地 Worker 统一在知识库的 `kb/` 启动 ACP 和 Pi，ACP 的 `session/new` 使用相同目录；iCode 形态以任务快照目录作为工作目录。远程 Worker 按服务地址复用本机缓存中的 `kb/`，下载的快照仍按任务单独存放。

Worker 提供脱敏后的基础正文快照与参考文档证据。提交时明确选择（CLI `--ref`、Web `reference_doc_ids`）的集合按原样冻结，未指定时由 Worker 在领取后自动选择并冻结脱敏正文。Agent 按首次提炼和修复提示中的绝对路径读取当前任务的快照清单和选定 Skill，清单中的文件路径以快照目录为基准。通用提示词要求 Agent 将主文档与清单中的参考文档一起分析，用它们印证、限定或质疑结论，并引用实际支撑结论的输入。Agent 可以把候选稿写入任务的 `candidate.json` 或直接返回 JSON，工具权限由适配器与运行环境控制。候选稿由 Worker 校验并提交，正式知识库、原始件、配置文件和队列由宿主维护。

### 2.3 自动选参考与证据冻结

提交时固定主文档、可用源码、profile 与 Skill。省略参考或传空列表的新任务在快照清单中写入 `reference_mode: auto` 与 `references_prepared: false`，表示待自动选参考；显式参考写入 `reference_mode: explicit` 并即刻冻结，三个入口（CLI、Web、流水线）共用同一快照代码，因此规则一致。

Worker 领取任务后、启动 Agent 前进入 `prepare` 阶段，在共享工作区锁下从当前索引选出参考并核实实际文档：优先取一跳已确认文档关系，其次取实体倒排与 CodeGraph 命中的精确锚点（接口路径、配置键、完整表名、可消歧代码符号），最后取既有草稿关联或共享实体。候选需在提交版基础正文（去除提炼章节并再次脱敏）中核实锚点，按优先级、锚点数量与 `doc_id` 稳定排序，默认最多 5 篇、合计 256 KiB。参考正文先写入 `inputs/pending/` 子目录，再以原子替换发布 `inputs/manifest.json`，发布前确认仍持有当前租约；未登记的 Markdown 不会被当成输入。一次成功冻结也包括空集合，区分「无匹配」与「索引不可用」，并写入任务事件。

清单中的参考项沿用 `input_id`、`doc_id`、`file`，追加 `base_fingerprint` 与选择依据。重领、自动重试与复用快照的手工 `retry` 使用冻结清单，索引变化不再重新选材；首次冻结前中断的任务可以重新准备，`rerun` 创建新任务并重新选材。缺少 `reference_mode` 的旧快照沿用其既有输入。

## 3. 持久化队列与运行语义

### 3.1 存储和运行

- 队列使用 `.kb-cli/jobs.sqlite`（SQLite WAL），独立于可重建的 `kb/index/index.sqlite`。每个任务处理一个 `doc_id`，批量提交返回每篇文档的结果。输入快照和候选产物位于 `.kb-cli/extract/<job_id>/`。提交在输入与配置快照落盘、任务记录持久化后返回。
- 运行 `kb-cli extract worker` 持续消费队列。终端或 Web 页面关闭后，已启动的独立 Worker 可继续处理。没有 Worker 时，队列继续保存任务，页面显示等待 Worker，并展示最近心跳。Worker 重启后接续未完成任务。
- 默认按可运行时间和提交顺序领取，工作区并发上限可配置，默认 1。领取通过 SQLite 事务写入租约；Worker 周期续租，每次尝试绑定领取令牌，发布前再次确认持有当前租约。执行顺序为领取 → `prepare`（准备并冻结参考证据）→ `agent_exec` → `validate` → `publish`。等待 Agent 时释放工作区锁，准备参考与提交正文、索引时短时持锁。
- 同一文档同时只允许一个排队、运行或待合并的任务，由任务库唯一约束保证。重复网络请求凭幂等键返回原受理结果；CLI 与 Web 并发提交同一文档返回已有任务及其配置。用户可取消排队或运行中的任务，也可驳回待合并候选，再提交新任务。进入发布阶段时，返回正在提交，由该次提交完成或恢复。
- 超时、暂时性模型服务错误或租约过期按配置退避重试，达到次数上限后进入 `failed`。缺少运行配置、产物格式错误或质量门禁失败时，记录具体错误供用户处理。手工重试创建关联原任务的新任务，复用原配置及证据快照，并校验所引用的输入版本仍匹配。重新提炼取当前文档和当前配置，适用于输入或配置已更新。

### 3.2 状态与可观察进度

| 任务状态 | 含义 |
|---|---|
| `queued` | 等待领取，显示队列顺序或下次可重试时间 |
| `running` | 当前阶段为准备输入、Agent 执行、结果校验、发布或索引恢复，显示耗时、尝试次数、最近心跳和已收到的阶段事件 |
| `pending_merge` | 候选已通过校验，等待人工合并或驳回 |
| `succeeded` | 结果已应用到正文与元数据，并已刷新索引 |
| `failed` | 本次任务结束，详情显示失败阶段、错误码和可执行操作 |
| `cancelled` | 已取消或候选已被驳回 |
| `superseded` | 当前版本已变化，所绑定的输入版本已失效 |

任务摘要包含 `job_id`、`doc_id`、`base_revision`、`base_fingerprint`、`profile_id`、`profile_version`、`mode`、`status`、`phase`、`attempt`、`max_attempts`、`reference_doc_ids`、`snapshot_dir`、`candidate_path`、`model`、`usage`、提交/开始/结束时间、最近心跳和错误摘要。Agent 执行阶段显示实际事件与运行时长，批量进度按各状态的任务数汇总。Web 界面读取经脱敏的阶段事件和错误摘要。

**用量与成本**：Worker 在 Agent 执行阶段汇总 `usage_update` 事件，归一化 `usage` 为 `input_tokens`、`output_tokens`、`cache_read_tokens`、`cache_write_tokens`、`total_tokens`、`cost`，并在 `POST /api/extraction/jobs/{job_id}/finish` 上报 `model` 与 `usage`；任务库持久化 `model` 与 `usage_json`。查询任务列表或详情时按 `model + usage` 追加派生字段 `cost`（USD，6 位小数）与 `cost_source`（`reported` 表示 Agent 自报成本、`pricing` 表示按 `.kb-cli/model_pricing.json` 价格表折算），两者都不可用时为 `null`。计价优先级为「Agent 上报 > 价格表」，公式与价格表同步机制见[模型定价与任务成本用量](./04_kb-cli命令行与Web管理端设计.md#45-模型定价与任务成本用量)。

**Worker 心跳**：心跳写入 `.kb-cli/jobs.sqlite` 的 `worker_heartbeats` 表，`status` 超过 **45 秒**未刷新即视为离线，`group_id` 相同的在线 Worker 归为一个集群组。心跳元数据包含 `group_id`、`group_type`（`tui` / `standalone`）、`host`、`ip`、`pid`、`started_at`、`processed_count`、`succeeded_count`、`failed_count`，远程 Worker 另带 `server`。空闲轮询时心跳间隔取 `min(15s, max(5s, poll_interval))`，保证长时间分块同步期间 Worker 仍被视为在线。Worker 协议路由为 `GET /api/extraction/workers`、`POST /api/extraction/workers/heartbeat`、`POST /api/extraction/workers/claim`、`POST /api/extraction/jobs/{job_id}/lease` 与 `POST /api/extraction/jobs/{job_id}/finish`。

## 4. 产物、发布与文档状态

1. **结果契约**。候选使用字符串版本 `1.0`，旧候选省略版本时按 `1.0` 读取。结果至少包含一条 `items[]`，每条有 `kind`（`fact`、`conflict`、`open_question`）、标题、正文与证据列表。证据由快照内的 `input_id`、整数行号区间和对应引文组成。Agent 生成的事实和冲突条目必须提供可定位证据。
2. **校验与供检索**。解析器校验候选结构，引用校验会按快照回读行号及引文。核心发布流程保存结构化的 `extraction.json`，并以 `extraction.md` 提供可检索的渲染结果。基础正文仍保存在 `doc.md`。Web 自定义合并按编辑后的条目重新校验其引用并记录来源。回答问题时，Agent 回核引文是否支持结论。
3. **版本检查与正文基线**。入队时记录目标文档的 `revision` 与输入指纹，提交前在工作区锁内重新比对目标版本及所引用的参考输入指纹。被引用的参考文档若已删除、废弃或其基础指纹与冻结清单不符，同样置为 `superseded` 并记录受影响的 `doc_id`，保留上次采用的产物与证据记录。Worker 自动发布、CLI `merge --job` 与 Web 合并共用这一判定。正文偏离 `machine_body_hash`（人工改过）或上游已有待合并稿时，Agent 结果以独立的任务候选保存，Web 界面复用 Diff 交互按 `job_id` 合并。合并请求校验 `expected_revision`，并要求先处理已有上游候选，再校验 Agent 候选依赖的版本。拒绝候选保留当前知识版本。
4. **提交与恢复**。Worker 自动发布和 CLI、Web 审核使用核心发布逻辑。先写萃取产物，再更新 `doc.meta.json` 的修订号及 `extraction.last_applied`。任务成功还要求索引刷新完成。如果文档已经提交而索引刷新失败，任务在原 `job_id` 的 `index` 阶段重新排队。再次领取时校验已采用的任务标识，复用已提交修订号并补跑索引。索引重试不消耗 Agent 尝试次数。

文档记录最后一次采用的结果及实际引用的参考文档。文档状态 `llm_processing_state` 来自基础内容、产物哈希和证据新鲜度。显式引用只依赖参考文档的基础内容。自动选材如在预算内附上既有萃取结果，会记录该产物哈希。已确认的文档关系沿用一次下游刷新，级联更新不会继续传播。引用状态变化只刷新派生状态，不改变正文、修订号或审核状态。`--with-llm` 控制流水线是否提交新的萃取任务。

## 5. 验收场景

| 场景 | 可观察结果 |
|---|---|
| 配置工作区 Skill | 用同一需求文档分别运行两套启动提示词和 Skill，产出可追溯到不同配置指纹的知识条目；项目中的业务边界与证据在 `search → fetch` 可定位 |
| 配置文件与网页互通 | 改 YAML 后刷新页面可见；网页保存后 CLI 使用同一配置；修改已有排队任务的配置时，旧任务保留快照，新任务采用更新版本 |
| 按类型选配置 | Word、Excel 和 Markdown 需求文档分别走各自的解析器，入库后使用同一个需求提炼配置；技术方案文档使用自身绑定的配置 |
| 手动与自动触发 | 默认运行治理后仅有已入库文档，手动发起后可追踪任务。带 `--with-llm` 运行时，入库后自动发起同一个功能，重复对该文档提交时返回已有活动任务 |
| 长任务与重启 | 提交一批任务后退出命令、关闭页面并重启 Worker；队列仍可查，超时任务按配置恢复或失败，同一结果只应用一次 |
| 文档状态与重跑 | 旧文档显示未提炼；首次应用后显示已提炼、来源及配置版本；重跑失败保留已采用结果；上游正文更新后显示提炼过期并可重新发起 |
| 审核与并发 | 模型输出期间修改文档、上传新版或人工编辑正文（偏离机器基线），过期任务或候选可见，正式文档及人工字段保持一致 |
| 自动选参考与引用过期 | 代码任务排队后入库匹配的契约文档，Worker 启动时自动选中并引用；关闭自动提交后修改该契约，代码文档显示提炼过期且不新增任务；再次触发并应用结果后恢复为已提炼 |
| Web 批量操作 | 用户可在 Web 端筛选未提炼、过期和已提炼文档，选中部分文档发起或重跑，并看到延迟重试、待合并及发布结果 |
