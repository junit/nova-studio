export type ScriptSkillSchemaFormat = 'description-map' | 'json-schema-2020-12'

export interface ScriptSkillTemplate {
  id: string
  label: string
  summary: string
  description: string
  pythonCode: string
  descriptionMap: Record<string, string>
  jsonSchema: Record<string, unknown>
}

export interface BuiltinHelperSpec {
  name: string
  signature: string
  summary: string
}

export const SCRIPT_SKILL_TEMPLATES: ScriptSkillTemplate[] = [
  {
    id: 'basic',
    label: '空白基础',
    summary: '最小可运行入口，回显或加工传入参数',
    description: '接收调用参数并执行自定义 Python 处理逻辑',
    pythonCode: 'def execute(**kwargs):\n    return {"ok": True, "params": kwargs}\n',
    descriptionMap: {
      query: '待处理的输入参数说明',
    },
    jsonSchema: {
      type: 'object',
      properties: {
        query: { type: 'string', description: '待处理的输入参数' },
      },
      required: [],
      additionalProperties: true,
    },
  },
  {
    id: 'cloud_query',
    label: '云接口查询',
    summary: '调用已授权的云接口检索与只读查询，返回结构化结果',
    description: '按域名或关键字查询云接口状态并汇总关键字段',
    pythonCode:
      'def execute(domain: str = "", limit: int = 20):\n' +
      '    apis = cloud_search_apis(domain or "Describe", limit=limit)\n' +
      '    return {"domain": domain, "matched_apis": len(apis), "items": apis[:5]}\n',
    descriptionMap: {
      domain: '参数 domain (string，可选，默认 "")',
      limit: '参数 limit (integer，可选，默认 20)',
    },
    jsonSchema: {
      type: 'object',
      properties: {
        domain: { type: 'string', description: '查询关键字或域名', default: '' },
        limit: { type: 'integer', description: '返回条目上限', default: 20 },
      },
      additionalProperties: false,
    },
  },
  {
    id: 'data_report',
    label: '数据汇总报表',
    summary: '对列表数据做聚合统计并生成结构化摘要',
    description: '统计输入列表明细数量、非空项与异常项摘要',
    pythonCode:
      'def execute(items: list = None, title: str = "巡检报告"):\n' +
      '    records = list(items or [])\n' +
      '    return {\n' +
      '        "title": title,\n' +
      '        "total": len(records),\n' +
      '        "preview": records[:10],\n' +
      '    }\n',
    descriptionMap: {
      items: '参数 items (array，可选，默认 None)',
      title: '参数 title (string，可选，默认 "巡检报告")',
    },
    jsonSchema: {
      type: 'object',
      properties: {
        items: { type: 'array', description: '待汇总的数据列表', default: [] },
        title: { type: 'string', description: '报表标题', default: '巡检报告' },
      },
      additionalProperties: false,
    },
  },
]

export const SCRIPT_SKILL_BUILTINS: BuiltinHelperSpec[] = [
  { name: 'cloud_call', signature: 'cloud_call(service, action, payload=None)', summary: '调用当前智能体已授权的通用云服务或 OpenAPI 接口' },
  { name: 'live_call', signature: 'live_call(action, payload=None)', summary: '快捷调用云直播 CSS 接口（需服务作用域包含 live）' },
  { name: 'im_call', signature: 'im_call(action, payload=None)', summary: '快捷调用即时通信 IM 接口（需服务作用域包含 im）' },
  { name: 'cloud_search_apis', signature: 'cloud_search_apis(query, service=None, limit=10)', summary: '按关键词检索可用云接口元数据与参数说明' },
  { name: 'save_file', signature: 'save_file(filename, content)', summary: '保存文本/CSV/JSON 产物到当前会话工作区并返回访问路径' },
  { name: 'render_chart', signature: 'render_chart(option, title="图表")', summary: '输出 ECharts 可视化图表配置供聊天界面渲染' },
  { name: 'create_pdf_report', signature: 'create_pdf_report(title, sections, filename=None)', summary: '生成多章节 PDF 巡检报告并返回下载路径' },
]

export function validateScriptSkillName(name: string): { valid: boolean; reason: string } {
  if (!name) {
    return { valid: false, reason: '请填写脚本英文标识（仅限字母、数字和下划线）' }
  }
  if (name.length > 128) {
    return { valid: false, reason: '脚本英文标识长度不能超过 128 个字符' }
  }
  if (!/^[A-Za-z0-9_]{1,128}$/.test(name)) {
    return { valid: false, reason: '仅支持英文字母、数字和下划线（示例：query_live_streams）' }
  }
  return { valid: true, reason: '' }
}

export function deriveSkillNameFromFilename(filename: string): string {
  const base = filename.split(/[\\/]/).pop() || ''
  const withoutExt = base.replace(/\.py$/i, '')
  const normalized = withoutExt
    .replace(/[^A-Za-z0-9_]+/g, '_')
    .replace(/_+/g, '_')
    .replace(/^_+|_+$/g, '')
    .slice(0, 128)
  return /^[A-Za-z0-9_]{1,128}$/.test(normalized) ? normalized : ''
}

export function buildExampleSchema(format: ScriptSkillSchemaFormat): Record<string, unknown> {
  if (format === 'json-schema-2020-12') {
    return {
      type: 'object',
      properties: {
        domain: { type: 'string', description: '目标域名或资源标识' },
        limit: { type: 'integer', description: '最大返回数量', default: 20 },
      },
      required: ['domain'],
      additionalProperties: false,
    }
  }
  return {
    domain: '目标域名或资源标识（字符串）',
    limit: '最大返回数量（整数，默认 20）',
  }
}

function splitTopLevelParams(rawParams: string): string[] {
  const parts: string[] = []
  let current = ''
  let parenDepth = 0
  let bracketDepth = 0
  let braceDepth = 0
  let quote: '"' | "'" | null = null
  let escaped = false

  for (let i = 0; i < rawParams.length; i++) {
    const ch = rawParams[i]
    if (quote) {
      current += ch
      if (escaped) {
        escaped = false
      } else if (ch === '\\') {
        escaped = true
      } else if (ch === quote) {
        quote = null
      }
      continue
    }
    if (ch === '"' || ch === "'") {
      quote = ch
      current += ch
      continue
    }
    if (ch === '(') parenDepth++
    else if (ch === ')') parenDepth = Math.max(0, parenDepth - 1)
    else if (ch === '[') bracketDepth++
    else if (ch === ']') bracketDepth = Math.max(0, bracketDepth - 1)
    else if (ch === '{') braceDepth++
    else if (ch === '}') braceDepth = Math.max(0, braceDepth - 1)

    if (ch === ',' && parenDepth === 0 && bracketDepth === 0 && braceDepth === 0) {
      if (current.trim()) parts.push(current.trim())
      current = ''
      continue
    }
    current += ch
  }
  if (current.trim()) parts.push(current.trim())
  return parts
}

function splitTopLevelOnce(text: string, separator: ':' | '='): [string, string | null] {
  let parenDepth = 0
  let bracketDepth = 0
  let braceDepth = 0
  let quote: '"' | "'" | null = null
  let escaped = false

  for (let i = 0; i < text.length; i++) {
    const ch = text[i]
    if (quote) {
      if (escaped) {
        escaped = false
      } else if (ch === '\\') {
        escaped = true
      } else if (ch === quote) {
        quote = null
      }
      continue
    }
    if (ch === '"' || ch === "'") {
      quote = ch
      continue
    }
    if (ch === '(') parenDepth++
    else if (ch === ')') parenDepth = Math.max(0, parenDepth - 1)
    else if (ch === '[') bracketDepth++
    else if (ch === ']') bracketDepth = Math.max(0, bracketDepth - 1)
    else if (ch === '{') braceDepth++
    else if (ch === '}') braceDepth = Math.max(0, braceDepth - 1)

    if (ch === separator && parenDepth === 0 && bracketDepth === 0 && braceDepth === 0) {
      return [text.slice(0, i).trim(), text.slice(i + 1).trim()]
    }
  }
  return [text.trim(), null]
}

function mapPythonAnnotationToJsonType(annotation: string | null): string {
  if (!annotation) return 'string'
  const lower = annotation.trim().toLowerCase()
  const base = lower.split('[')[0].trim()
  if (base === 'str') return 'string'
  if (base === 'int') return 'integer'
  if (base === 'float') return 'number'
  if (base === 'bool') return 'boolean'
  if (base === 'list' || base === 'sequence' || base === 'tuple') return 'array'
  if (base === 'dict' || base === 'mapping') return 'object'
  if (lower.startsWith('optional[')) {
    const inner = annotation.slice(annotation.indexOf('[') + 1, annotation.lastIndexOf(']'))
    return mapPythonAnnotationToJsonType(inner)
  }
  return 'string'
}

function extractExecuteParamBlock(code: string): string | null {
  const match = /(?:^|\n)\s*def\s+execute\s*\(/.exec(code)
  if (!match) return null
  let cursor = match.index + match[0].length
  let depth = 1
  let quote: '"' | "'" | null = null
  let escaped = false
  let content = ''

  while (cursor < code.length && depth > 0) {
    const ch = code[cursor++]
    if (quote) {
      content += ch
      if (escaped) escaped = false
      else if (ch === '\\') escaped = true
      else if (ch === quote) quote = null
      continue
    }
    if (ch === '"' || ch === "'") {
      quote = ch
      content += ch
      continue
    }
    if (ch === '(') depth++
    else if (ch === ')') {
      depth--
      if (depth === 0) break
    }
    content += ch
  }
  return depth === 0 ? content : null
}

function parseLiteralDefault(raw: string): unknown {
  const trimmed = raw.trim()
  if (trimmed === 'None') return null
  if (trimmed === 'True') return true
  if (trimmed === 'False') return false
  if (/^-?\d+$/.test(trimmed)) return Number.parseInt(trimmed, 10)
  if (/^-?\d+\.\d+$/.test(trimmed)) return Number.parseFloat(trimmed)
  if ((trimmed.startsWith('"') && trimmed.endsWith('"')) || (trimmed.startsWith("'") && trimmed.endsWith("'"))) {
    return trimmed.slice(1, -1)
  }
  if (trimmed === '[]') return []
  if (trimmed === '{}') return {}
  return undefined
}

export function inferSchemaFromPythonCode(
  code: string,
  format: ScriptSkillSchemaFormat,
): { schema: Record<string, unknown>; paramsCount: number } {
  const rawBlock = extractExecuteParamBlock(code)
  if (rawBlock === null) {
    return {
      schema: format === 'json-schema-2020-12'
        ? { type: 'object', properties: {}, additionalProperties: true }
        : {},
      paramsCount: 0,
    }
  }

  const parsedParams: Array<{ name: string; jsonType: string; hasDefault: boolean; defaultRaw: string | null }> = []
  for (const token of splitTopLevelParams(rawBlock)) {
    const cleaned = token.replace(/#[^\n]*/g, '').trim()
    if (!cleaned || cleaned === '/' || cleaned === '*' || cleaned.startsWith('*')) continue
    const [lhs, defaultRaw] = splitTopLevelOnce(cleaned, '=')
    const [paramName, annotation] = splitTopLevelOnce(lhs, ':')
    const trimmedName = paramName.trim()
    if (!trimmedName || trimmedName === 'self' || !/^[A-Za-z_][A-Za-z0-9_]*$/.test(trimmedName)) continue
    parsedParams.push({
      name: trimmedName,
      jsonType: mapPythonAnnotationToJsonType(annotation),
      hasDefault: defaultRaw !== null,
      defaultRaw,
    })
  }

  if (parsedParams.length === 0) {
    return {
      schema: format === 'json-schema-2020-12'
        ? { type: 'object', properties: {}, additionalProperties: true }
        : {},
      paramsCount: 0,
    }
  }

  if (format === 'description-map') {
    const schema: Record<string, string> = {}
    for (const p of parsedParams) {
      schema[p.name] = p.hasDefault
        ? `参数 ${p.name} (${p.jsonType}，可选，默认 ${p.defaultRaw})`
        : `参数 ${p.name} (${p.jsonType}，必填)`
    }
    return { schema, paramsCount: parsedParams.length }
  }

  const properties: Record<string, Record<string, unknown>> = {}
  const required: string[] = []
  for (const p of parsedParams) {
    const prop: Record<string, unknown> = { type: p.jsonType, description: `参数 ${p.name}` }
    if (p.hasDefault && p.defaultRaw !== null) {
      const parsedDefault = parseLiteralDefault(p.defaultRaw)
      if (parsedDefault !== undefined && parsedDefault !== null) {
        prop.default = parsedDefault
      }
    } else {
      required.push(p.name)
    }
    properties[p.name] = prop
  }

  const schema: Record<string, unknown> = {
    type: 'object',
    properties,
    ...(required.length > 0 ? { required } : {}),
    additionalProperties: false,
  }
  return { schema, paramsCount: parsedParams.length }
}

export function formatJsonSchemaText(text: string): string {
  let parsed: unknown
  try {
    parsed = JSON.parse(text)
  } catch {
    throw new Error('入参契约必须是有效的 JSON 对象')
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    throw new Error('入参契约必须是有效的 JSON 对象')
  }
  return JSON.stringify(parsed, null, 2)
}

function defaultValueForJsonType(prop: Record<string, unknown>): unknown {
  if ('default' in prop) return prop.default
  switch (prop.type) {
    case 'integer':
    case 'number':
      return 0
    case 'boolean':
      return false
    case 'array':
      return []
    case 'object':
      return {}
    default:
      return ''
  }
}

export function buildDefaultDebugArgs(schemaText: string, format: ScriptSkillSchemaFormat): string {
  try {
    const parsed = JSON.parse(schemaText)
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return '{}'
    if (format === 'json-schema-2020-12') {
      const props = (parsed as { properties?: unknown }).properties
      if (!props || typeof props !== 'object' || Array.isArray(props)) return '{}'
      const result: Record<string, unknown> = {}
      for (const [key, value] of Object.entries(props)) {
        if (value && typeof value === 'object' && !Array.isArray(value)) {
          result[key] = defaultValueForJsonType(value as Record<string, unknown>)
        } else {
          result[key] = ''
        }
      }
      return JSON.stringify(result, null, 2)
    }
    const keys = Object.keys(parsed)
    if (keys.length === 0) return '{}'
    const result: Record<string, string> = {}
    for (const key of keys) result[key] = ''
    return JSON.stringify(result, null, 2)
  } catch {
    return '{}'
  }
}
