export const DOC_CATEGORY_COLORS: Record<string, string> = {
  code: '#258252',
  product_doc: '#0d9488',
  design_doc: '#6366f1',
  ops_doc: '#c26a3a',
  api_doc: '#0284c7',
  runbook: '#ca8a04',
}

export const SYMBOL_KIND_COLORS: Record<string, string> = {
  class: '#ea580c',
  interface: '#0891b2',
  method: '#9333ea',
  function: '#2563eb',
  module: '#475569',
  package: '#db2777',
  table: '#b45309',
  script: '#64748b',
}

const FALLBACK_COLORS = ['#4b7f66', '#7c5cc4', '#c26a3a', '#0e7490', '#a06a9c', '#8a7b2f']

export function colorForGroup(kind: string, group: string): string {
  const table = kind === 'symbol' ? SYMBOL_KIND_COLORS : DOC_CATEGORY_COLORS
  if (table[group]) return table[group]
  let hash = 0
  for (let i = 0; i < group.length; i += 1) hash = (hash * 31 + group.charCodeAt(i)) >>> 0
  return FALLBACK_COLORS[hash % FALLBACK_COLORS.length]
}

const DOC_CATEGORY_LABELS: Record<string, string> = {
  code: '代码文档',
  product_doc: '产品文档',
  design_doc: '设计文档',
  ops_doc: '运维文档',
  api_doc: '接口文档',
  runbook: '操作手册',
}

const SYMBOL_KIND_LABELS: Record<string, string> = {
  class: '类',
  interface: '接口',
  method: '方法',
  function: '函数',
  module: '模块',
  package: '包',
  table: '表',
  script: '脚本',
}

export function groupLabel(kind: string, group: string): string {
  const table = kind === 'symbol' ? SYMBOL_KIND_LABELS : DOC_CATEGORY_LABELS
  return table[group] ?? group
}

export const EDGE_COLORS: Record<string, string> = {
  calls: '#5b7c99',
  imports: '#8a9bb0',
  extends: '#a06a9c',
  implements: '#a06a9c',
  references: '#3f8f6b',
  depends_on: '#3f8f6b',
  causes: '#b4633f',
  resolves: '#2f7d5c',
  supersedes: '#8a7b2f',
  tests: '#0e7490',
  uses_config: '#c08a3e',
  reads_table: '#4f8fa8',
  writes_table: '#b4633f',
  declares: '#b9c9c0',
}

export function colorForEdge(type: string): string {
  return EDGE_COLORS[type] ?? '#9aa8a0'
}

export const EDGE_LABELS: Record<string, string> = {
  calls: '调用',
  imports: '导入',
  extends: '继承',
  implements: '实现',
  references: '引用',
  depends_on: '依赖',
  causes: '导致',
  resolves: '解决',
  supersedes: '取代',
  tests: '测试',
  uses_config: '使用配置',
  reads_table: '读表',
  writes_table: '写表',
  declares: '定义',
}

export function edgeLabel(type: string): string {
  return EDGE_LABELS[type] ?? type
}
