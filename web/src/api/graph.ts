import { apiFetch } from './client'

export interface GraphNodeMeta {
  doc_id?: string
  title?: string
  category?: string
  scenario?: string
  status?: string
  update_state?: string
  tags?: string[]
  summary?: string
  path?: string
  owner?: string | null
  updated_at?: string
  symbol_id?: string
  repo_id?: string
  lang?: string
  kind?: string
  name?: string
  qualified_name?: string
  file_path?: string
  start_line?: number
  end_line?: number
}

export interface GraphNode {
  id: string
  kind: 'doc' | 'symbol'
  label: string
  group: string
  degree: number
  meta: GraphNodeMeta
}

export interface GraphEdge {
  id: string
  edge_id?: string
  source: string
  target: string
  type: string
  scope: 'doc' | 'code'
  effective_state?: string
  origins?: string[]
  origin: 'metadata' | 'markdown' | 'ast' | 'inferred'
  readonly: boolean
  weight: number
  note?: string | null
}

export interface GraphStats {
  node_count: number
  edge_count: number
  doc_nodes: number
  symbol_nodes: number
  doc_edges: number
  code_edges: number
  isolated_nodes: number
  total_doc_candidates: number
  total_symbol_candidates: number
  total_nodes: number
}

export interface GraphFacets {
  categories?: string[]
  scenarios?: string[]
  relation_types?: string[]
  symbol_kinds?: string[]
  langs?: string[]
  repos?: string[]
  tags?: string[]
}

export interface GraphPayload {
  index_ready: boolean
  ast_ready: boolean
  scope: string
  limit: number
  truncated: boolean
  generation_id: string | null
  stats: GraphStats
  facets: GraphFacets
  nodes: GraphNode[]
  edges: GraphEdge[]
  /** Non-empty when stored review decisions were unreadable and got ignored. */
  warnings?: string[]
}

export interface GraphQuery {
  scope: string
  q?: string
  category?: string | null
  tags?: string[]
  relationTypes?: string[]
  edgeTypes?: string[]
  symbolKinds?: string[]
  limit?: number
}

type PackedEdgeTuple = [number, number, number, 0 | 1, number]

interface RawGraphPayload extends Omit<GraphPayload, 'edges'> {
  edge_types: string[]
  edge_origins: Array<GraphEdge['origin']>
  edges: PackedEdgeTuple[]
}

export async function fetchGraph(query: GraphQuery): Promise<GraphPayload> {
  const params = new URLSearchParams()
  params.set('scope', query.scope)
  params.set('limit', String(query.limit ?? 1000))
  if (query.q) params.set('q', query.q)
  if (query.category) params.set('category', query.category)
  if (query.tags?.length) params.set('tags', query.tags.join(','))
  if (query.relationTypes?.length) params.set('relation_types', query.relationTypes.join(','))
  if (query.edgeTypes?.length) params.set('edge_types', query.edgeTypes.join(','))
  if (query.symbolKinds?.length) params.set('symbol_kinds', query.symbolKinds.join(','))
  const raw = await apiFetch<RawGraphPayload>(`/api/graph?${params.toString()}`)
  const nodes = raw.nodes || []
  const edgeTypes = raw.edge_types || []
  const edgeOrigins = raw.edge_origins || []
  const edges: GraphEdge[] = []
  for (let i = 0; i < (raw.edges || []).length; i += 1) {
    const row = raw.edges[i]
    const s = nodes[row[0]]
    const t = nodes[row[1]]
    if (!s || !t) continue
    const type = edgeTypes[row[2]] ?? ''
    const scope = row[3] === 0 ? 'doc' : 'code'
    const origin = edgeOrigins[row[4]] ?? (scope === 'code' ? 'ast' : 'metadata')
    edges.push({
      id: `e${i}`,
      source: s.id,
      target: t.id,
      type,
      scope,
      effective_state: 'active',
      origin,
      origins: [origin],
      readonly: origin !== 'metadata',
      weight: 1,
    })
  }
  return {
    index_ready: raw.index_ready,
    ast_ready: raw.ast_ready,
    scope: raw.scope,
    limit: raw.limit,
    truncated: raw.truncated,
    generation_id: raw.generation_id,
    stats: raw.stats,
    facets: raw.facets,
    nodes,
    edges,
    warnings: raw.warnings,
  }
}

export interface KnowledgeEvidence {
  evidence_id: string
  origin: string
  producer: string
  source_revision: string | null
  locator: Record<string, unknown>
  actor?: { actor_id: string; actor_kind: string; identity_source: string } | null
  recorded_at?: string | null
  reason?: string | null
  note?: string | null
}

export interface KnowledgeEdge {
  edge_id: string
  source_node_id: string
  predicate: string
  target_node_id: string
  resolution_state: string
  effective_state: string
  origins: string[]
  updated_at?: string | null
  evidence: KnowledgeEvidence[]
  /** Current revision of the source document; null when the source is not a document. */
  source_revision?: number | null
}

export interface KnowledgeEdgesPayload {
  edges: KnowledgeEdge[]
  /** Non-empty when stored review decisions were unreadable and got ignored. */
  warnings?: string[]
  node_version: {
    node_id: string
    content_revision: string | null
    node_type: string
  } | null
  node_detail?: GraphNodeMeta | null
}

export function fetchKnowledgeEdges(nodeId: string, effectiveState = 'active'): Promise<KnowledgeEdgesPayload> {
  const params = new URLSearchParams({ node_id: nodeId, direction: 'both', effective_state: effectiveState })
  return apiFetch<KnowledgeEdgesPayload>(`/api/knowledge/edges?${params.toString()}`)
}
