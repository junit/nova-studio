/**
 * Helpers for presenting prompt-cache hit/savings ratios and exact prefix
 * divergence segments on assistant message metrics bars.
 */

import type { MessageMetrics } from '@/components/panels/agent/types'

export interface CacheDiagnosticsView {
  showCacheBadge: boolean
  hitPct: number
  savedPct: number
  cacheTooltip: string
  divergenceCount: number
  divergenceTooltip: string
}

export function describeDivergenceSegment(segment: string): string {
  const raw = String(segment || '').trim()
  if (raw === 'model') return '模型切换'
  if (raw === 'tools') return '工具列表变动'
  if (raw === 'system') return '系统提示词变动'
  const msgMatch = raw.match(/^messages\[(\d+)\]$/)
  if (msgMatch) return `历史消息[${msgMatch[1]}]变动`
  return raw || '未知段落变动'
}

export function formatCacheDiagnostics(metrics?: MessageMetrics): CacheDiagnosticsView {
  if (!metrics) {
    return {
      showCacheBadge: false,
      hitPct: 0,
      savedPct: 0,
      cacheTooltip: '',
      divergenceCount: 0,
      divergenceTooltip: '',
    }
  }

  const econ = metrics.cache_economics
  const cachedTokens = Number(metrics.cached_input_tokens ?? econ?.total_cached_tokens ?? 0) || 0
  const inputTokens = Number(metrics.input_tokens ?? econ?.total_input_tokens ?? 0) || 0
  const hitRatio = Number(metrics.cache_hit_ratio ?? econ?.cache_hit_ratio ?? 0) || 0
  const savedRatio = Number(econ?.estimated_saved_ratio ?? 0) || 0

  const hitPct = Math.max(0, Math.min(100, Math.round(hitRatio * 100)))
  const savedPct = Math.max(0, Math.min(100, Math.round(savedRatio * 100)))
  const showCacheBadge = cachedTokens > 0

  const cacheTooltipParts = [`命中 Prompt Cache: ${cachedTokens} / ${inputTokens} 输入 Tokens`]
  if (savedPct > 0) cacheTooltipParts.push(`估算节省输入成本约 ${savedPct}%`)
  if (econ && typeof econ.keep_alive_worthwhile === 'boolean') {
    cacheTooltipParts.push(econ.keep_alive_worthwhile ? '保活收益为正' : '建议按需冷启（不保活）')
  }

  let events: Array<{ step: number; diverged_at: string }> = []
  if (Array.isArray(econ?.divergence_events) && econ.divergence_events.length > 0) {
    events = econ.divergence_events
      .filter((item) => item && typeof item.diverged_at === 'string' && item.diverged_at.trim())
      .map((item) => ({
        step: Number(item.step || 0),
        diverged_at: item.diverged_at.trim(),
      }))
  } else if (Array.isArray(metrics.steps)) {
    events = metrics.steps
      .filter((step) => typeof step.prefix_diverged_at === 'string' && step.prefix_diverged_at.trim())
      .map((step) => ({
        step: Number(step.step || 0),
        diverged_at: String(step.prefix_diverged_at).trim(),
      }))
  }

  const divergenceCount = Number(econ?.divergence_count ?? events.length) || events.length
  const divergenceTooltip =
    events.length > 0
      ? [
          '检测到前缀缓存漂移（以下位置破坏了 KV 复用）：',
          ...events.map((ev) => `步骤 ${ev.step}: ${describeDivergenceSegment(ev.diverged_at)} (${ev.diverged_at})`),
        ].join('\n')
      : divergenceCount > 0
        ? `检测到 ${divergenceCount} 次前缀缓存漂移`
        : ''

  return {
    showCacheBadge,
    hitPct,
    savedPct,
    cacheTooltip: cacheTooltipParts.join(' · '),
    divergenceCount,
    divergenceTooltip,
  }
}
