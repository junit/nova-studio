import { queryJsonResponse } from './response-filter.ts'
import { interpolateString } from './workbench-variables.ts'
import type { ClassifiedInvokeResponse } from './workbench-protocol.ts'

export type AssertionTarget = 'status' | 'cost_ms' | 'json_path' | 'header' | 'body_text'

export type AssertionOperator =
  | 'equals'
  | 'not_equals'
  | 'contains'
  | 'exists'
  | 'lt'
  | 'lte'
  | 'gt'
  | 'gte'
  | 'matches'

export interface AssertionRule {
  id: string
  enabled: boolean
  target: AssertionTarget
  property: string
  operator: AssertionOperator
  expected: string
}

export interface AssertionResult {
  rule: AssertionRule
  passed: boolean
  actual: string
  expectedResolved: string
  message: string
}

export interface AssertionSummary {
  total: number
  passed: number
  failed: number
  results: AssertionResult[]
}

export const ASSERTION_TARGET_LABELS: Record<AssertionTarget, string> = {
  status: 'HTTP 状态码',
  cost_ms: '耗时 (ms)',
  json_path: 'JSON 路径',
  header: '响应头',
  body_text: '响应文本',
}

export const ASSERTION_OPERATOR_LABELS: Record<AssertionOperator, string> = {
  equals: '==',
  not_equals: '!=',
  contains: '包含',
  exists: '存在',
  lt: '<',
  lte: '<=',
  gt: '>',
  gte: '>=',
  matches: '正则',
}

export function createAssertionRule(
  template: 'http_200' | 'latency_1000' | 'json_field' | 'header_json' | 'blank' = 'blank'
): AssertionRule {
  const id = `asr_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 7)}`
  switch (template) {
    case 'http_200':
      return { id, enabled: true, target: 'status', property: '', operator: 'equals', expected: '200' }
    case 'latency_1000':
      return { id, enabled: true, target: 'cost_ms', property: '', operator: 'lt', expected: '1000' }
    case 'json_field':
      return { id, enabled: true, target: 'json_path', property: '$.ErrorCode', operator: 'equals', expected: '0' }
    case 'header_json':
      return {
        id,
        enabled: true,
        target: 'header',
        property: 'content-type',
        operator: 'contains',
        expected: 'application/json',
      }
    default:
      return { id, enabled: true, target: 'status', property: '', operator: 'equals', expected: '200' }
  }
}

export function describeAssertionRule(rule: AssertionRule): string {
  const targetLabel = ASSERTION_TARGET_LABELS[rule.target] || rule.target
  const prop = rule.target === 'json_path' || rule.target === 'header' ? rule.property.trim() : ''
  const subject = prop ? `${targetLabel} ${prop}` : targetLabel
  const opLabel = ASSERTION_OPERATOR_LABELS[rule.operator] || rule.operator
  if (rule.operator === 'exists') {
    return `${subject} ${opLabel}`
  }
  return `${subject} ${opLabel} ${rule.expected ?? ''}`.trim()
}

function formatScalarOrJson(value: any): string {
  if (value === null) return 'null'
  if (value === undefined) return ''
  if (typeof value === 'string') return value
  if (typeof value === 'number' || typeof value === 'boolean') return String(value)
  try {
    return JSON.stringify(value)
  } catch {
    return String(value)
  }
}

function extractActualValue(
  rule: AssertionRule,
  responseInfo: ClassifiedInvokeResponse,
  rawResponse: any
): { found: boolean; actual: string; error?: string } {
  switch (rule.target) {
    case 'status': {
      const code = responseInfo.httpStatus ?? rawResponse?.invocation?.http_status
      if (code !== undefined && code !== null && String(code) !== '') {
        return { found: true, actual: String(code) }
      }
      if (responseInfo.isOk) {
        return { found: true, actual: '200' }
      }
      return { found: false, actual: '' }
    }
    case 'cost_ms': {
      const ms = rawResponse?.cost_ms ?? rawResponse?.invocation?.cost_ms
      if (ms !== undefined && ms !== null && String(ms) !== '') {
        return { found: true, actual: String(ms) }
      }
      return { found: false, actual: '' }
    }
    case 'header': {
      const targetKey = rule.property.trim().toLowerCase()
      if (!targetKey) {
        return { found: false, actual: '', error: '请填写响应头名称' }
      }
      const headers = responseInfo.responseHeaders || {}
      for (const [k, v] of Object.entries(headers)) {
        if (k.toLowerCase() === targetKey) {
          return { found: true, actual: String(v) }
        }
      }
      return { found: false, actual: '' }
    }
    case 'json_path': {
      const path = rule.property.trim()
      if (!path) {
        return { found: false, actual: '', error: '请填写 JSON 路径（如 $.ErrorCode）' }
      }
      const source = responseInfo.prettyPayload ?? rawResponse?.response ?? rawResponse
      const queried = queryJsonResponse(source, path)
      if (queried.error) {
        return { found: false, actual: '', error: queried.error }
      }
      if (!queried.matched || queried.result === undefined) {
        return { found: false, actual: '' }
      }
      return { found: true, actual: formatScalarOrJson(queried.result) }
    }
    case 'body_text': {
      const source = responseInfo.prettyPayload ?? rawResponse?.response ?? rawResponse
      const text = formatScalarOrJson(source)
      return { found: text !== '', actual: text }
    }
    default:
      return { found: false, actual: '', error: `不支持的断言目标: ${String(rule.target)}` }
  }
}

export function evaluateAssertions(
  rules: AssertionRule[],
  responseInfo: ClassifiedInvokeResponse,
  rawResponse: any,
  varMap?: Record<string, string>
): AssertionSummary | null {
  if (!rawResponse || responseInfo.isDryRun || rawResponse?.status === 'cancelled') {
    return null
  }
  const activeRules = (rules || []).filter((r) => r && r.enabled)
  if (activeRules.length === 0) {
    return { total: 0, passed: 0, failed: 0, results: [] }
  }

  const results: AssertionResult[] = activeRules.map((rule) => {
    const expectedResolved = interpolateString(rule.expected ?? '', varMap || {}).output
    const extracted = extractActualValue(rule, responseInfo, rawResponse)
    if (extracted.error) {
      return {
        rule,
        passed: false,
        actual: extracted.actual,
        expectedResolved,
        message: extracted.error,
      }
    }

    const { found, actual } = extracted
    let passed = false
    let message = ''

    switch (rule.operator) {
      case 'exists':
        passed = found && (rule.target === 'json_path' || rule.target === 'header' || actual !== '')
        message = passed ? '字段存在' : '目标字段不存在'
        break
      case 'equals':
        passed = found && actual === expectedResolved
        message = passed ? '完全匹配' : found ? `实际值 "${actual}" 不等于 "${expectedResolved}"` : '未找到目标值'
        break
      case 'not_equals':
        passed = !found || actual !== expectedResolved
        message = passed ? '满足不等于条件' : `实际值等于 "${expectedResolved}"`
        break
      case 'contains':
        passed = found && actual.includes(expectedResolved)
        message = passed ? '包含期望内容' : found ? `实际值未包含 "${expectedResolved}"` : '未找到目标值'
        break
      case 'lt':
      case 'lte':
      case 'gt':
      case 'gte': {
        if (!found || actual.trim() === '' || expectedResolved.trim() === '') {
          passed = false
          message = !found ? '未找到目标值' : '数值比较需要非空的实际值与期望值'
          break
        }
        const aNum = Number(actual)
        const eNum = Number(expectedResolved)
        if (!Number.isFinite(aNum) || !Number.isFinite(eNum)) {
          passed = false
          message = `无法进行数值比较：实际值 "${actual}" / 期望值 "${expectedResolved}"`
          break
        }
        if (rule.operator === 'lt') passed = aNum < eNum
        else if (rule.operator === 'lte') passed = aNum <= eNum
        else if (rule.operator === 'gt') passed = aNum > eNum
        else passed = aNum >= eNum
        const opText = ASSERTION_OPERATOR_LABELS[rule.operator]
        message = passed ? `${aNum} ${opText} ${eNum}` : `${aNum} 不满足 ${opText} ${eNum}`
        break
      }
      case 'matches': {
        if (!found) {
          passed = false
          message = '未找到目标值'
          break
        }
        try {
          const re = new RegExp(expectedResolved)
          passed = re.test(actual)
          message = passed ? '正则匹配成功' : `实际值未匹配正则 /${expectedResolved}/`
        } catch (err: any) {
          passed = false
          message = `正则表达式无效: ${err?.message || String(err)}`
        }
        break
      }
      default:
        passed = false
        message = `不支持的比较操作: ${String(rule.operator)}`
    }

    return { rule, passed, actual, expectedResolved, message }
  })

  const passedCount = results.filter((r) => r.passed).length
  return {
    total: results.length,
    passed: passedCount,
    failed: results.length - passedCount,
    results,
  }
}
