import React, { useCallback, useEffect, useRef, useState } from 'react'
import { ExternalLink, Loader2, Package, Plug, RefreshCw, SlidersHorizontal } from 'lucide-react'
import { getAccessToken } from '@/lib/auth'
import { formatExtensionErrorDetail } from '../../extensions/types'
import { BotSecretsSection } from './BotSecretsSection'

interface ExtensionAssetItem {
  id: string
  kind: string
  name: string
  visibility: string
  enabled: boolean
  config?: Record<string, any>
  install?: { enabled?: boolean } | null
}

interface Props {
  botId: string
  refreshKey?: number
  onOpenManager: (opts?: { tab?: 'mcp' | 'skill_package'; connectionId?: string; packageId?: string }) => void
  onOpenExtensionsCenter?: (opts?: { tab?: 'mcp' | 'skill_package'; assetId?: string }) => void
  onBindingsChanged?: () => void
  showToast: (toast: { type: 'success' | 'error' | 'info'; message: string }, duration?: number) => void
}

export const AgentExtensionsTab: React.FC<Props> = ({
  botId,
  refreshKey,
  onOpenManager,
  onOpenExtensionsCenter,
  onBindingsChanged,
  showToast,
}) => {
  const [assets, setAssets] = useState<ExtensionAssetItem[]>([])
  const [personalBindings, setPersonalBindings] = useState<string[]>([])
  const [templateBindings, setTemplateBindings] = useState<string[]>([])
  const [loading, setLoading] = useState(true)
  const [busyId, setBusyId] = useState('')
  const [error, setError] = useState('')
  const selfRefreshRef = useRef(false)

  const load = useCallback(async () => {
    const token = getAccessToken()
    setLoading(true)
    setError('')
    try {
      const [catRes, bindRes] = await Promise.all([
        fetch('/api/extensions', { cache: 'no-store' }),
        fetch(`/api/extensions/bots/${encodeURIComponent(botId)}/bindings`, { cache: 'no-store' }),
      ])
      if (!catRes.ok || !bindRes.ok) throw new Error('无法读取扩展绑定列表')
      const catData = await catRes.json()
      const bindData = await bindRes.json()
      if (token !== getAccessToken()) return
      setAssets(Array.isArray(catData?.assets) ? catData.assets : [])
      setPersonalBindings(Array.isArray(bindData?.personal) ? bindData.personal : [])
      setTemplateBindings(Array.isArray(bindData?.templates) ? bindData.templates : [])
    } catch (err: any) {
      if (token === getAccessToken()) setError(String(err?.message || err))
    } finally {
      if (token === getAccessToken()) setLoading(false)
    }
  }, [botId])

  useEffect(() => {
    if (selfRefreshRef.current) {
      selfRefreshRef.current = false
      return
    }
    void load()
  }, [load, refreshKey])

  const toggleBinding = async (asset: ExtensionAssetItem) => {
    if (busyId) return
    const isLinked = personalBindings.includes(asset.id)
    setBusyId(asset.id)
    try {
      const res = await fetch(
        `/api/extensions/bots/${encodeURIComponent(botId)}/bindings/${encodeURIComponent(asset.id)}`,
        {
          method: !isLinked ? 'PUT' : 'DELETE',
        },
      )
      const rawText = await res.text()
      let data: any = null
      if (rawText) {
        try { data = JSON.parse(rawText) } catch { data = null }
      }
      if (!res.ok) throw new Error(formatExtensionErrorDetail(data, rawText, res.status))
      if (Array.isArray(data?.personal)) {
        setPersonalBindings(data.personal)
      } else {
        setPersonalBindings((prev) =>
          !isLinked ? Array.from(new Set([...prev, asset.id])) : prev.filter((id) => id !== asset.id),
        )
      }
      if (Array.isArray(data?.templates)) {
        setTemplateBindings(data.templates)
      }
      selfRefreshRef.current = true
      onBindingsChanged?.()
      showToast({
        type: 'success',
        message: !isLinked ? `已挂载「${asset.name}」` : `已解除「${asset.name}」挂载`,
      })
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setBusyId('')
    }
  }

  const mcpAssets = assets.filter((item) => item.kind === 'mcp')
  const skillAssets = assets.filter((item) => item.kind === 'skill_package')

  const renderGroup = (title: string, icon: React.ReactNode, list: ExtensionAssetItem[], kind: 'mcp' | 'skill_package') => (
    <section className="space-y-2 rounded-2xl border border-slate-200 bg-white p-3.5 shadow-2xs dark:border-slate-800 dark:bg-slate-900">
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-1.5 text-xs font-bold text-slate-800 dark:text-slate-100">
          {icon}
          <span>{title}</span>
          <span className="font-mono text-[10px] font-normal text-slate-400">({list.length})</span>
        </div>
        <button
          type="button"
          onClick={() => (onOpenExtensionsCenter ? onOpenExtensionsCenter({ tab: kind }) : onOpenManager({ tab: kind }))}
          className="text-[11px] text-blue-600 hover:underline dark:text-blue-400 cursor-pointer"
        >
          管理与授权
        </button>
      </div>

      {list.length === 0 ? (
        <div className="rounded-xl border border-dashed border-slate-200 py-4 text-center text-[11px] text-slate-400 dark:border-slate-800">
          暂无{title}，可前往「系统配置 → MCP 与技能」添加并配置。
        </div>
      ) : (
        <div className="space-y-1.5">
          {list.map((item) => {
            const isPersonal = personalBindings.includes(item.id)
            const isTemplate = templateBindings.includes(item.id)
            const linked = isPersonal || isTemplate
            const canToggle =
              isPersonal ||
              (item.enabled && (kind === 'mcp' ? item.visibility === 'personal' : Boolean(item.install?.enabled)))
            return (
              <div
                key={item.id}
                className={`flex items-center justify-between gap-2 rounded-xl border px-3 py-2 text-xs ${
                  linked
                    ? 'border-blue-200 bg-blue-50/40 dark:border-blue-800/70 dark:bg-blue-950/20'
                    : 'border-slate-200 bg-slate-50/50 dark:border-slate-800 dark:bg-slate-950/40'
                }`}
              >
                <button
                  type="button"
                  onClick={() =>
                    onOpenExtensionsCenter
                      ? onOpenExtensionsCenter({ tab: kind, assetId: item.id })
                      : onOpenManager(
                          kind === 'mcp' ? { tab: 'mcp', connectionId: item.id } : { tab: 'skill_package', packageId: item.id },
                        )
                  }
                  className="min-w-0 flex-1 text-left cursor-pointer"
                >
                  <div className="flex items-center gap-1.5">
                    <span className="truncate font-semibold text-slate-800 dark:text-slate-100">{item.name}</span>
                    <span className="shrink-0 rounded bg-slate-200/70 px-1 py-0.2 text-[9px] text-slate-600 dark:bg-slate-800 dark:text-slate-400">
                      {item.visibility === 'shared' ? '共享模板' : '个人'}
                    </span>
                    {isTemplate && (
                      <span className="shrink-0 rounded bg-purple-100 px-1 py-0.2 text-[9px] text-purple-700 dark:bg-purple-950/60 dark:text-purple-300">
                        公共模板
                      </span>
                    )}
                    {!item.enabled && (
                      <span className="shrink-0 rounded bg-rose-100 px-1 py-0.2 text-[9px] text-rose-700 dark:bg-rose-950/60 dark:text-rose-300">
                        已停用
                      </span>
                    )}
                  </div>
                  <div className="truncate text-[10px] text-slate-500 dark:text-slate-400">
                    {kind === 'mcp'
                      ? item.config?.usage_instructions || item.config?.description || '点击配置工具权限与使用说明'
                      : !item.enabled
                      ? '已停用，点击前往管理'
                      : item.install?.enabled
                      ? `已安装 · 可在对话中 @${item.name} 直接调用`
                      : '尚未安装个人版本，点击前往安装'}
                  </div>
                </button>
                {kind === 'mcp' && isPersonal && (
                  <button
                    type="button"
                    onClick={() => onOpenManager({ tab: 'mcp', connectionId: item.id })}
                    className="rounded-md p-1 text-slate-400 hover:bg-slate-200/70 hover:text-slate-700 dark:hover:bg-slate-800 dark:hover:text-slate-200 cursor-pointer"
                    title="配置此智能体的工具范围"
                    aria-label={`配置 ${item.name} 的智能体工具范围`}
                  >
                    <SlidersHorizontal className="h-3.5 w-3.5" />
                  </button>
                )}
                <button
                  type="button"
                  disabled={!canToggle || busyId === item.id}
                  aria-pressed={isPersonal}
                  onClick={() => void toggleBinding(item)}
                  className={`relative inline-flex h-5 w-9 shrink-0 items-center rounded-full transition-colors disabled:opacity-40 ${
                    isPersonal ? 'bg-blue-600 cursor-pointer' : canToggle ? 'bg-slate-300 dark:bg-slate-700 cursor-pointer' : 'bg-slate-200 dark:bg-slate-800 cursor-not-allowed'
                  }`}
                  title={
                    !canToggle
                      ? !item.enabled
                        ? '已停用，启用后才可挂载'
                        : kind === 'mcp'
                        ? '共享模板需先在「系统配置 → MCP 与技能」创建个人连接'
                        : '请先安装个人版本'
                      : isPersonal
                      ? '解除关联'
                      : '挂载到当前助手'
                  }
                >
                  <span
                    className={`inline-block h-3.5 w-3.5 transform rounded-full bg-white transition-transform ${
                      isPersonal ? 'translate-x-4.5' : 'translate-x-0.5'
                    }`}
                  />
                </button>
              </div>
            )
          })}
        </div>
      )}
    </section>
  )

  return (
    <div className="space-y-3">
      <div className="flex items-center justify-between gap-2 rounded-xl border border-slate-200 bg-slate-50/70 px-3 py-2 text-[11px] dark:border-slate-800 dark:bg-slate-950/60">
        <span className="text-slate-600 dark:text-slate-300">勾选即可为当前助手挂载或解除 MCP 与技能包；对话内输入 <code className="rounded bg-slate-200/80 px-1 dark:bg-slate-800">@</code> 可单轮钉选。</span>
        <div className="flex shrink-0 items-center gap-1.5">
          <button
            type="button"
            onClick={() => void load()}
            className="rounded-md p-1 text-slate-500 hover:bg-slate-200/70 dark:hover:bg-slate-800 cursor-pointer"
            title="刷新列表"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
          </button>
          {onOpenExtensionsCenter && (
            <button
              type="button"
              onClick={() => onOpenExtensionsCenter()}
              className="inline-flex items-center gap-1 rounded-lg bg-blue-600 px-2.5 py-1 text-[10px] font-medium text-white hover:bg-blue-500 cursor-pointer"
              title="前往系统配置 → MCP 与技能"
            >
              <span>全局管理</span>
              <ExternalLink className="h-2.5 w-2.5" />
            </button>
          )}
        </div>
      </div>

      {error && <p role="alert" className="text-xs text-rose-600">{error}</p>}
      {loading && assets.length === 0 ? (
        <div className="flex items-center justify-center gap-2 py-8 text-xs text-slate-400">
          <Loader2 className="h-4 w-4 animate-spin text-blue-500" />
          <span>加载扩展中…</span>
        </div>
      ) : (
        <>
          {renderGroup('MCP 外部服务', <Plug className="h-3.5 w-3.5 text-purple-500" />, mcpAssets, 'mcp')}
          {renderGroup('标准技能包 (SKILL.md)', <Package className="h-3.5 w-3.5 text-amber-500" />, skillAssets, 'skill_package')}
        </>
      )}
      <BotSecretsSection botId={botId} showToast={showToast} />
    </div>
  )
}
