import React, { useState } from 'react'
import { ExternalLink, ShieldCheck } from 'lucide-react'
import { useApiStore } from '@/stores/apiStore'

export interface BotCapabilitiesData {
  cloud?: boolean | null
  sandbox_shell?: boolean | null
  sandbox_coding?: boolean | null
  sandbox_template?: 'analytics' | 'coding' | null
  web_search?: boolean | null
  web_fetch?: boolean | null
  browser?: boolean | null
  delegation?: boolean | null
  memory?: boolean | null
  knowledge?: boolean | null
  mcp?: boolean | null
  skill_packages?: boolean | null
  script_skills?: boolean | null
  default_read_only?: boolean
}

interface CapabilityItemMeta {
  key: keyof Omit<BotCapabilitiesData, 'default_read_only' | 'sandbox_template'>
  label: string
  hint: string
  lightweightOff?: boolean
}

const CAPABILITY_ITEMS: CapabilityItemMeta[] = [
  { key: 'cloud', label: '云业务接口', hint: 'cloud_call / 搜索与文档检索', lightweightOff: true },
  { key: 'sandbox_shell', label: '工作区 Shell', hint: '隔离容器 /work 命令执行', lightweightOff: true },
  { key: 'sandbox_coding', label: '代码开发沙箱', hint: 'Git/Python/Node 代码容器与原生编辑工具', lightweightOff: true },
  { key: 'web_search', label: '联网搜索', hint: 'web_search 公开网页检索' },
  { key: 'web_fetch', label: '网页抓取', hint: 'web_fetch 正文 / JSON / PDF' },
  { key: 'browser', label: '隔离浏览器', hint: 'Chromium 动态页面与实时桌面', lightweightOff: true },
  { key: 'delegation', label: '协同委派', hint: 'call_agent 委派其他助手', lightweightOff: true },
  { key: 'memory', label: '长期记忆', hint: '跨会话记忆与经验三库检索' },
  { key: 'knowledge', label: '知识库检索', hint: '混合 RAG 文档检索' },
  { key: 'mcp', label: 'MCP 扩展', hint: '调用已绑定外部 MCP 工具' },
  { key: 'skill_packages', label: '标准技能包', hint: 'SKILL.md 与 skill:// 读取' },
  { key: 'script_skills', label: '脚本技能', hint: '单助手 Python 脚本技能', lightweightOff: true },
]

interface Props {
  serviceScope: string
  readonlyDefinition: boolean
  canEdit: boolean
  capabilities: BotCapabilitiesData
  globalCapabilities?: Record<string, boolean>
  isSaving?: boolean
  onChangeServiceScope: (scope: string) => void
  onChangeCapabilities: (next: BotCapabilitiesData) => void
  onOpenSystemSettings?: () => void
}

export const AgentCapabilitiesSection: React.FC<Props> = ({
  serviceScope,
  readonlyDefinition,
  canEdit,
  capabilities,
  globalCapabilities = {},
  isSaving = false,
  onChangeServiceScope,
  onChangeCapabilities,
  onOpenSystemSettings,
}) => {
  const cloudServices = useApiStore((state) => state.cloudServices)
  const [showFineGrained, setShowFineGrained] = useState(false)
  const normScope = (serviceScope || 'all').toLowerCase()
  const isLightweight = normScope === 'none'

  const effectiveValue = (item: CapabilityItemMeta): boolean => {
    const globalOn = globalCapabilities[item.key] !== false
    if (!globalOn) return false
    const override = capabilities[item.key]
    if (typeof override === 'boolean') return override
    if (isLightweight && item.lightweightOff) return false
    return true
  }
  const enabledCount = CAPABILITY_ITEMS.filter((item) => effectiveValue(item)).length

  const toggleItem = (item: CapabilityItemMeta) => {
    if (!canEdit || isSaving) return
    const globalOn = globalCapabilities[item.key] !== false
    if (!globalOn) return
    const current = effectiveValue(item)
    onChangeCapabilities({ ...capabilities, [item.key]: !current })
  }

  return (
    <div className="space-y-3 rounded-2xl border border-slate-200 bg-white p-3.5 shadow-2xs dark:border-slate-800 dark:bg-slate-900">
      <div className="flex items-center justify-between gap-2">
        <div>
          <div className="text-xs font-bold text-slate-800 dark:text-slate-100">能力开关与范围</div>
          <div className="text-[10px] text-slate-400">单助手仅能收紧全局策略；全局未开启项需先去系统配置启用</div>
        </div>
        {onOpenSystemSettings && (
          <button
            type="button"
            onClick={onOpenSystemSettings}
            className="inline-flex shrink-0 items-center gap-1 rounded-lg border border-slate-200 px-2 py-1 text-[10px] text-blue-600 hover:bg-blue-50 dark:border-slate-700 dark:text-blue-400 dark:hover:bg-blue-950/40 cursor-pointer"
          >
            <span>系统策略</span>
            <ExternalLink className="h-2.5 w-2.5" />
          </button>
        )}
      </div>

      <label className="block space-y-1 text-[11px]">
        <span className="font-medium text-slate-600 dark:text-slate-300">云业务接口作用域</span>
        <select
          aria-label="云业务接口作用域"
          value={normScope}
          disabled={!canEdit || readonlyDefinition || isSaving}
          onChange={(e) => onChangeServiceScope(e.target.value)}
          className="w-full rounded-lg border border-slate-200 bg-slate-50 px-2.5 py-1.5 text-xs text-slate-800 disabled:opacity-60 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
        >
          <option value="all">全量云服务（默认）</option>
          <option value="none">轻量对话模式（默认关闭云接口与沙箱）</option>
          {cloudServices.map((svc) => (
            <option key={svc.id} value={svc.id.toLowerCase()}>
              仅限 {svc.name} ({svc.id})
            </option>
          ))}
        </select>
      </label>

      <label className="block space-y-1 text-[11px]">
        <span className="font-medium text-slate-600 dark:text-slate-300">沙箱执行模板</span>
        <select
          aria-label="沙箱执行模板"
          value={capabilities.sandbox_template === 'coding' ? 'coding' : 'analytics'}
          disabled={!canEdit || isSaving || globalCapabilities.sandbox_coding === false}
          onChange={(e) => {
            const nextTpl = e.target.value === 'coding' ? 'coding' : 'analytics'
            if (nextTpl === 'coding') {
              onChangeCapabilities({
                ...capabilities,
                sandbox_template: 'coding',
                sandbox_coding: true,
              })
            } else {
              onChangeCapabilities({
                ...capabilities,
                sandbox_template: 'analytics',
              })
            }
          }}
          className="w-full rounded-lg border border-slate-200 bg-slate-50 px-2.5 py-1.5 text-xs text-slate-800 disabled:opacity-60 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
        >
          <option value="analytics">数据分析模板（默认 · 轻量断网）</option>
          <option value="coding">代码开发模板（Coding · Git / Python / Node.js）</option>
        </select>
        {globalCapabilities.sandbox_coding === false && (
          <span className="block text-[10px] text-slate-400">
            全局未开启「代码开发沙箱」，需管理员先在系统策略中启用
          </span>
        )}
      </label>

      <div className="rounded-lg border border-slate-200/80 bg-slate-50/40 dark:border-slate-800 dark:bg-slate-950/30">
        <button
          type="button"
          aria-expanded={showFineGrained}
          onClick={() => setShowFineGrained((prev) => !prev)}
          className="flex w-full cursor-pointer items-center justify-between px-3 py-2 text-left text-[11px] font-medium text-slate-600 hover:text-slate-900 dark:text-slate-300 dark:hover:text-slate-100"
        >
          <span>细粒度能力开关（高级）</span>
          <span className="text-[10px] font-normal text-slate-400">
            已开启 {enabledCount} / {CAPABILITY_ITEMS.length} 项 {showFineGrained ? '▾' : '▸'}
          </span>
        </button>
        {showFineGrained && (
        <div className="grid grid-cols-1 gap-1.5 border-t border-slate-200/70 p-2.5 sm:grid-cols-2 dark:border-slate-800">
        {CAPABILITY_ITEMS.map((item) => {
          const globalOn = globalCapabilities[item.key] !== false
          const checked = effectiveValue(item)
          const disabled = !canEdit || isSaving || !globalOn
          return (
            <button
              key={item.key}
              type="button"
              disabled={disabled}
              aria-pressed={checked}
              onClick={() => toggleItem(item)}
              className={`flex items-center justify-between gap-2 rounded-xl border px-2.5 py-2 text-left transition-colors ${
                !globalOn
                  ? 'cursor-not-allowed border-dashed border-slate-200 bg-slate-50/70 opacity-60 dark:border-slate-800 dark:bg-slate-950/50'
                  : checked
                  ? 'cursor-pointer border-blue-200 bg-blue-50/60 dark:border-blue-800/80 dark:bg-blue-950/30'
                  : 'cursor-pointer border-slate-200 bg-slate-50/40 hover:bg-slate-100/70 dark:border-slate-800 dark:bg-slate-950/40 dark:hover:bg-slate-800/40'
              }`}
            >
              <div className="min-w-0">
                <div className="flex items-center gap-1.5 text-[11px] font-semibold text-slate-800 dark:text-slate-100">
                  <span className="truncate">{item.label}</span>
                  {!globalOn && (
                    <span className="shrink-0 rounded bg-slate-200/80 px-1 py-0.2 text-[9px] font-normal text-slate-600 dark:bg-slate-800 dark:text-slate-400">
                      全局未开
                    </span>
                  )}
                </div>
                <div className="truncate text-[10px] text-slate-500 dark:text-slate-400">{item.hint}</div>
              </div>
              <span
                className={`relative inline-flex h-4 w-7 shrink-0 items-center rounded-full transition-colors ${
                  checked ? 'bg-blue-600' : 'bg-slate-300 dark:bg-slate-700'
                }`}
              >
                <span
                  className={`inline-block h-3 w-3 transform rounded-full bg-white transition-transform ${
                    checked ? 'translate-x-3.5' : 'translate-x-0.5'
                  }`}
                />
              </span>
            </button>
          )
        })}
        </div>
        )}
      </div>

      <label className="flex cursor-pointer items-center justify-between gap-2 rounded-xl border border-emerald-200/80 bg-emerald-50/40 px-3 py-2 text-[11px] dark:border-emerald-900/50 dark:bg-emerald-950/20">
        <div className="flex items-center gap-2 min-w-0">
          <ShieldCheck className="h-3.5 w-3.5 shrink-0 text-emerald-600 dark:text-emerald-400" />
          <div className="min-w-0">
            <div className="font-semibold text-emerald-900 dark:text-emerald-200">默认开启只读安全模式</div>
            <div className="text-[10px] text-emerald-700/80 dark:text-emerald-300/70">切换到本助手时自动禁止写入、删除与 Shell 变更（对话中可随时切换）</div>
          </div>
        </div>
        <input
          type="checkbox"
          disabled={!canEdit || isSaving}
          checked={Boolean(capabilities.default_read_only)}
          onChange={(e) => onChangeCapabilities({ ...capabilities, default_read_only: e.target.checked })}
          className="h-3.5 w-3.5 accent-emerald-600 shrink-0"
        />
      </label>
    </div>
  )
}
