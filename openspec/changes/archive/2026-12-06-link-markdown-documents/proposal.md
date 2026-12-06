# Proposal

## Why

已入库文档正文中的 Markdown 链接表达了明确的引用关系。索引目前只接收元数据关系，导致这些引用在图谱与关联查询中缺失。

## What Changes

- 将可唯一解析到已入库文档的 Markdown 正文链接索引为有向 `references` 边。
- 在增量索引和全量重建中维护链接边，在文档详情、图谱和 CLI 关联查询中展示结果。
- 保留手工关系的优先级，正文链接边通过编辑正文更新。
- 关系只反映当前已提交正文；本变更不保存历史正文或过去的链接状态。

## Capabilities

### New Capabilities

### Modified Capabilities

- `kb-index` 自动提取、解析和刷新正文链接关系。

## Impact

涉及 Markdown 解析、SQLite 索引、文档详情和图谱。Python 端直接声明已随 Typer 安装的 CommonMark 解析器 markdown-it-py。
