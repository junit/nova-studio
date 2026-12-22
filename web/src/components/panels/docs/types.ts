export interface UrlParamItem {
  name: string
  description: string
}

export interface RequestFieldItem {
  name: string
  type: string
  required: string
  description: string
}

export interface ExampleItem {
  title: string
  content: string
  clean_json?: string
}

export interface ResponseFieldItem {
  name: string
  type: string
  description: string
}

export interface ErrorCodeItem {
  code: string
  description: string
  solution?: string
}

export type DocSourceMode = 'html' | 'api' | 'openapi' | 'aliyun_acs3' | 'custom'
export type DocSyncMode = 'auto' | 'html' | 'api'

export interface StructuredDoc {
  doc_id: number
  api_id: string
  title: string
  doc_url: string
  sync_time: string | null
  status: 'synced' | 'not_synced' | 'error'
  source_mode?: DocSourceMode
  requested_mode?: DocSyncMode
  overview: string
  rate_limit?: string
  request_url_sample?: string
  url_params: UrlParamItem[]
  request_body_fields: RequestFieldItem[]
  request_examples: ExampleItem[]
  response_body_fields: ResponseFieldItem[]
  response_examples: ExampleItem[]
  error_codes: ErrorCodeItem[]
  callbacks?: string[]
  notes?: string[]
}

export type DocSyncErrorCategory =
  | 'rate_limited'
  | 'timeout'
  | 'network'
  | 'not_found'
  | 'server_error'
  | 'parse_error'
  | 'unknown'

export interface DocSyncErrorItem {
  api_id?: string
  doc_id: number
  name: string
  service_type?: string
  error_category?: DocSyncErrorCategory | string
  error_code?: string
  error: string
  hint?: string
  attempts?: number
}

export interface DocSyncStatus {
  task_id?: string | null
  status?: string
  is_running: boolean
  mode?: DocSyncMode
  service?: string | null
  concurrency?: number
  total: number
  completed: number
  success_count: number
  skipped_count?: number
  retried_count?: number
  error_count: number
  rate_limit_hits?: number
  is_cooling_down?: boolean
  cooldown_sec?: number
  percent: number
  current_name: string
  current_doc_id: number
  start_time: string | null
  end_time: string | null
  error_summary?: Record<string, number>
  failed_api_ids?: string[]
  errors: DocSyncErrorItem[]
}

export interface DocSummary {
  total_apis: number
  synced_count: number
  not_synced_count: number
  synced_percent: number
  synced_api_ids?: string[]
  last_sync_time: string | null
  is_running: boolean
}

export interface ParsedRateLimitSpec {
  raw: string
  coreBadge: string
  recommendedInterval: string
  isRichSpec: boolean
  metrics: Array<{ label: string; value: string }>
  rules: string[]
  notices: string[]
}

/**
 * Parse raw rate-limit text into structured metrics, rules, and notice items.
 */
export function parseRateLimitSpec(rawInput?: string): ParsedRateLimitSpec | null {
  if (!rawInput || !rawInput.trim()) return null
  const raw = rawInput.trim()

  let coreBadge = ''
  const secMatch = raw.match(
    /(\d+\s*(?:次|条)\s*\/\s*[秒sS]|每秒\s*\d+\s*次|\d+\s*QPS[^\s，。]*|\d+\s*次\s*\/\s*s)/i
  )
  if (secMatch) {
    coreBadge = secMatch[1].replace(/\s+/g, '')
  } else {
    const minMatch = raw.match(/(\d+\s*(?:次|条)\s*\/\s*(?:分|分钟))/i)
    if (minMatch) {
      coreBadge = minMatch[1].replace(/\s+/g, '')
    } else {
      const dayMatch = raw.match(/(\d+\s*(?:次|条)\s*\/\s*(?:天|日))/i)
      if (dayMatch) {
        coreBadge = dayMatch[1].replace(/\s+/g, '')
      } else {
        coreBadge = raw.length <= 16 ? raw : raw.slice(0, 15) + '...'
      }
    }
  }

  let recommendedInterval = ''
  const secRate = raw.match(
    /(\d+(?:\.\d+)?)\s*(?:次\s*\/\s*秒|次\/s|QPS|次每秒)|每秒\s*(\d+(?:\.\d+)?)\s*次/i
  )
  if (secRate) {
    const rVal = parseFloat(secRate[1] || secRate[2])
    if (rVal > 0) {
      const ms = Math.round(1000.0 / rVal)
      recommendedInterval = ms < 1000 ? `≥ ${ms}ms` : `≥ ${(ms / 1000).toFixed(1)}s`
    }
  } else if (raw.includes('天') || raw.includes('日')) {
    recommendedInterval = '建议单次 ≥ 1s'
  }

  const hasDaily = /\d+\s*(?:条|次)\s*\/\s*(?:天|日)|日累计/.test(raw)
  const hasMsgRate = /\d+\s*(?:条|次)\s*\/\s*(?:分|分钟)/.test(raw)
  const hasPayloadOrInterval = /KB|分片|最长间隔|缓冲|续流/.test(raw)
  const hasTier = /(?:旗舰版|企业版|专业版)[：:]\s*\d+/.test(raw)
  const rateMatches = new Set(raw.match(/\d+\s*(?:次|条)\s*\/\s*[秒sS天日分]+/g) || [])
  const isRichSpec = hasDaily || hasMsgRate || hasPayloadOrInterval || hasTier || rateMatches.size > 1

  let mainText = raw
  let noticeItems: string[] = []
  const noticeMatch = raw.match(/注意[：:](.*)/s)
  if (noticeMatch) {
    mainText = raw.slice(0, noticeMatch.index).trim()
    noticeItems = noticeMatch[1]
      .split(/[。\n]+/)
      .map((s) => s.trim())
      .filter(Boolean)
  }

  const metrics: Array<{ label: string; value: string }> = []
  const metricMatches = Array.from(
    raw.matchAll(
      /([^：:，,。\n]{2,25})[：:]\s*([0-9]+(?:\.[0-9]+)?\s*(?:次|条|KB|秒|s)\s*(?:\/\s*(?:秒|分|分钟|天|日|s))?)/g
    )
  )
  metricMatches.forEach((m) => {
    let rawLabel = m[1].trim()
    rawLabel = rawLabel.replace(
      /^(默认|后台接口限制了|建议使用|体验版和开发版限制|体验版和开发版无法调整)/,
      ''
    )
    rawLabel = rawLabel.replace(/^(接口|服务端)\s*/, '')
    const val = m[2].trim()
    if (rawLabel && !metrics.some((item) => item.label === rawLabel)) {
      metrics.push({ label: rawLabel, value: val })
    }
  })

  const streamMatch = raw.match(/续流频率[为：:]\s*([0-9]+\s*次\s*\/\s*[秒sS])/i)
  if (streamMatch && !metrics.some((m) => m.label.includes('续流'))) {
    metrics.unshift({ label: '续流请求频率', value: streamMatch[1].trim() })
  }

  const sizeMatch = raw.match(/(?:消息大小|包大小|单包)\s*([<≤]?\s*\d+\s*(?:KB|MB|B))/i)
  if (sizeMatch && !metrics.some((m) => m.label.includes('大小'))) {
    metrics.push({ label: '消息大小上限', value: sizeMatch[1].trim() })
  }

  const intervalMatch = raw.match(/(?:分片间隔|最长间隔|推送间隔|间隔)[^0-9]{0,10}([>≥<≤]?\s*[0-9]+\s*(?:秒|s))/i)
  if (intervalMatch && !metrics.some((m) => m.label.includes('间隔'))) {
    metrics.push({ label: '最长间隔限制', value: `≤ ${intervalMatch[1].trim()}` })
  }

  const rawRuleItems = mainText
    .split(/[。\n]+/)
    .map((s) => s.trim())
    .filter(Boolean)

  const cleanRules = rawRuleItems.filter((r) => {
    const isPureMetric = metrics.some(
      (m) => r.includes(m.value) && r.length <= m.label.length + m.value.length + 12
    )
    const cleanR = r.replace(/^.*?同时存在.*?限制[：:]\s*/, '').trim()
    const isPureAfterSub = metrics.some(
      (m) => cleanR.includes(m.value) && cleanR.length <= m.label.length + m.value.length + 12
    )
    return !isPureMetric && !isPureAfterSub
  })

  return {
    raw,
    coreBadge,
    recommendedInterval,
    isRichSpec,
    metrics,
    rules: cleanRules,
    notices: noticeItems,
  }
}
