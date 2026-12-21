export type OpenApiAccessLevel = 'read' | 'write' | 'high_risk'
export type OpenApiTreeGroupBy = 'tag' | 'path'

export interface OpenApiTreeEndpoint {
  api_id: string
  name: string
  command?: string
  http_method: string
  path_template: string
  category?: string
  subcategory?: string
  path?: string[]
  access_level: OpenApiAccessLevel
  is_destructive?: boolean
  field_count?: number
  request_body_mode?: string
  request_content_type?: string
  request_media_types?: string[]
}

export interface OpenApiTreeNode {
  name: string
  path: string[]
  pathKey: string
  level: number
  subNodes: OpenApiTreeNode[]
  endpoints: OpenApiTreeEndpoint[]
  totalCount: number
  riskCounts: Record<OpenApiAccessLevel, number>
}

export interface OpenApiTreeFilter {
  query?: string
  method?: string
  risk?: string
}

const SYNTHETIC_DEFAULT_BUCKETS = new Set(['常规', 'default', 'Default'])

/**
 * Derive static REST path segments for path-prefix grouping.
 * Example: "/api/v3/pet/{petId}/uploadImage" -> ["api", "v3"] or "/pet/{petId}" -> ["pet"]
 */
export function derivePathPrefixSegments(pathTemplate: string): string[] {
  const cleaned = (pathTemplate || '').trim().split('?')[0]
  const rawParts = cleaned
    .split('/')
    .map((s) => s.trim())
    .filter(Boolean)
  const staticParts: string[] = []
  for (const part of rawParts) {
    if (part.startsWith('{') && part.endsWith('}')) {
      continue
    }
    staticParts.push(part)
    if (staticParts.length >= 2) break
  }
  if (staticParts.length === 0) {
    return ['/']
  }
  return staticParts.map((seg, idx) => (idx === 0 ? `/${seg}` : seg))
}

/**
 * Derive hierarchical folder segments for an OpenAPI endpoint.
 */
export function deriveEndpointTreePath(
  ep: OpenApiTreeEndpoint,
  groupBy: OpenApiTreeGroupBy = 'tag'
): string[] {
  if (groupBy === 'path') {
    return derivePathPrefixSegments(ep.path_template || '')
  }

  let segments: string[] = []
  if (Array.isArray(ep.path) && ep.path.length > 0) {
    segments = ep.path.map((s) => String(s || '').trim()).filter(Boolean)
  } else {
    segments = [ep.category, ep.subcategory]
      .map((s) => String(s || '').trim())
      .filter(Boolean)
  }

  // Strip trailing synthetic "常规" folder from legacy cached OpenAPI catalogs
  if (segments.length > 1 && SYNTHETIC_DEFAULT_BUCKETS.has(segments[segments.length - 1])) {
    segments = segments.slice(0, -1)
  }

  if (segments.length === 0) {
    const derived = derivePathPrefixSegments(ep.path_template || '')
    return [derived[0]?.replace(/^\//, '') || '未分组']
  }

  return segments
}

export function filterOpenApiEndpoints<T extends OpenApiTreeEndpoint>(
  endpoints: T[],
  filter: OpenApiTreeFilter
): T[] {
  const q = (filter.query || '').trim().toLowerCase()
  const methodFilter = (filter.method || 'ALL').trim().toUpperCase()
  const riskFilter = (filter.risk || 'ALL').trim().toLowerCase()

  return endpoints.filter((ep) => {
    const epMethod = (ep.http_method || 'GET').toUpperCase()
    if (methodFilter !== 'ALL' && epMethod !== methodFilter) {
      return false
    }
    const epRisk = (ep.access_level || 'write').toLowerCase()
    if (riskFilter !== 'all' && epRisk !== riskFilter) {
      return false
    }
    if (!q) return true
    const haystack = [
      ep.name,
      ep.path_template,
      ep.http_method,
      ep.command,
      ep.api_id,
      ep.category,
      ep.subcategory,
      ...(ep.path || []),
      ep.request_body_mode,
      ep.request_content_type,
    ]
      .filter(Boolean)
      .join(' ')
      .toLowerCase()
    return haystack.includes(q)
  })
}

export function buildOpenApiEndpointTree(
  endpoints: OpenApiTreeEndpoint[],
  groupBy: OpenApiTreeGroupBy = 'tag'
): OpenApiTreeNode[] {
  interface InternalNode {
    name: string
    path: string[]
    pathKey: string
    level: number
    children: Map<string, InternalNode>
    endpoints: OpenApiTreeEndpoint[]
  }

  const rootMap = new Map<string, InternalNode>()

  for (const ep of endpoints) {
    const segments = deriveEndpointTreePath(ep, groupBy)
    let currentMap = rootMap
    let currentPath: string[] = []

    segments.forEach((seg, idx) => {
      currentPath = [...currentPath, seg]
      const pathKey = `${groupBy}:::${currentPath.join(':::')}`
      const level = idx + 1
      if (!currentMap.has(seg)) {
        currentMap.set(seg, {
          name: seg,
          path: currentPath,
          pathKey,
          level,
          children: new Map(),
          endpoints: [],
        })
      }
      const node = currentMap.get(seg)!
      if (idx === segments.length - 1) {
        node.endpoints.push(ep)
      }
      currentMap = node.children
    })
  }

  function convert(node: InternalNode): OpenApiTreeNode {
    const subNodes = Array.from(node.children.values()).map(convert)
    const riskCounts: Record<OpenApiAccessLevel, number> = {
      read: 0,
      write: 0,
      high_risk: 0,
    }
    for (const ep of node.endpoints) {
      const lvl: OpenApiAccessLevel =
        ep.access_level === 'read' || ep.access_level === 'high_risk'
          ? ep.access_level
          : 'write'
      riskCounts[lvl] += 1
    }
    let childTotal = 0
    for (const child of subNodes) {
      childTotal += child.totalCount
      riskCounts.read += child.riskCounts.read
      riskCounts.write += child.riskCounts.write
      riskCounts.high_risk += child.riskCounts.high_risk
    }
    return {
      name: node.name,
      path: node.path,
      pathKey: node.pathKey,
      level: node.level,
      subNodes,
      endpoints: node.endpoints,
      totalCount: node.endpoints.length + childTotal,
      riskCounts,
    }
  }

  return Array.from(rootMap.values()).map(convert)
}

export function collectNodeApiIds(node: OpenApiTreeNode): string[] {
  const ids: string[] = []
  for (const ep of node.endpoints) {
    ids.push(ep.api_id)
  }
  for (const child of node.subNodes) {
    ids.push(...collectNodeApiIds(child))
  }
  return ids
}

export function collectAllTreeKeys(nodes: OpenApiTreeNode[]): string[] {
  const keys: string[] = []
  const visit = (list: OpenApiTreeNode[]) => {
    for (const node of list) {
      keys.push(node.pathKey)
      if (node.subNodes.length > 0) {
        visit(node.subNodes)
      }
    }
  }
  visit(nodes)
  return keys
}

export function getBodyModeTag(ep: Pick<OpenApiTreeEndpoint, 'request_body_mode' | 'request_content_type'>): string | null {
  const mode = (ep.request_body_mode || '').toLowerCase()
  const ct = (ep.request_content_type || '').toLowerCase()
  if (mode === 'binary') return 'Binary'
  if (mode === 'form-data') return 'Multipart'
  if (mode === 'urlencoded') return 'Form'
  if (mode === 'raw') {
    if (ct.includes('xml')) return 'XML'
    if (ct.includes('html')) return 'HTML'
    return 'Raw'
  }
  return null
}
