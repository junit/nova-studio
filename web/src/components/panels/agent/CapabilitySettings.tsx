import type React from 'react'
import { useEffect, useState } from 'react'
import { ChevronDown, Globe, Plug, Shield, ShieldCheck } from 'lucide-react'
import { SegmentedControl } from '@/components/ui/segmented-control'
import { Switch } from '@/components/ui/switch'
import { WebSearchSettingsCard, type WebSearchSettingsCardHandle } from './WebSearchSettingsCard'
import type { CapabilityCatalog, CapabilityDraft, SettingsPage, WebsiteMode } from '@/lib/agent-settings'
import { effectiveCapability, selectedCapability, toggleCapability, webLimits } from '@/lib/agent-settings'

const contextLabels: Record<string, string> = {
  agent: '主会话',
  delegate: '协同任务',
  script_skill: '脚本技能',
  skill_package_script: '技能包脚本',
}

const inputClass =
  'h-9 w-full rounded-xl border border-slate-200 bg-white px-3 text-xs text-slate-900 transition-colors placeholder:text-slate-400 focus-visible:border-blue-500 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500/20 disabled:opacity-60 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100 dark:placeholder:text-slate-500'

const textareaClass =
  'w-full rounded-xl border border-slate-200 bg-white px-3 py-2 text-xs text-slate-900 transition-colors placeholder:text-slate-400 focus-visible:border-blue-500 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500/20 disabled:opacity-60 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100 dark:placeholder:text-slate-500'

const WEBSITE_MODE_OPTIONS: ReadonlyArray<{ value: WebsiteMode; label: string }> = [
  { value: 'disabled', label: '关闭' },
  { value: 'allowlist', label: '仅指定域名' },
  { value: 'all_public', label: '允许全部公网 HTTPS' },
]

const groups = [
  { title: '数据与内容', hint: '文档解析、知识检索、长期记忆与提示词编排', ids: ['files', 'pdf', 'charts', 'knowledge', 'memory', 'prompt'] },
  { title: '执行与协作', hint: '外部服务调用、脚本技能、工作区 Shell、代码开发沙箱、MCP 工具与多智能体委派', ids: ['cloud', 'live_urls', 'script_skills', 'sandbox_shell', 'sandbox_coding', 'skill_packages', 'skill_package_scripts', 'mcp', 'delegation', 'bot_creation'] },
]
const NETWORK_MANAGED_CAP_IDS = new Set(['web_fetch', 'web_search', 'browser'])

function WebsiteFields({
  prefix,
  mode,
  allowed,
  denied,
  onMode,
  onAllowed,
  onDenied,
  errorField,
  disabled,
}: {
  prefix: 'web' | 'extension' | 'browser'
  mode: WebsiteMode
  allowed: string
  denied: string
  errorField: string
  disabled: boolean
  onMode: (mode: WebsiteMode) => void
  onAllowed: (text: string) => void
  onDenied: (text: string) => void
}) {
  const scopeLabel = prefix === 'web' ? '网页读取访问范围' : prefix === 'browser' ? '浏览器沙箱访问范围' : '扩展网络访问范围'
  const allowedLabel = prefix === 'web' ? '允许域名' : prefix === 'browser' ? '浏览器允许域名' : '扩展允许域名'
  const deniedLabel = prefix === 'web' ? '网页拒绝域名' : prefix === 'browser' ? '浏览器拒绝域名' : '扩展拒绝域名'
  return (
    <div className="space-y-4">
      <div className="space-y-1.5">
        <label htmlFor={`${prefix}-mode`} className="block text-xs font-medium text-slate-700 dark:text-slate-300">
          访问范围
        </label>
        <SegmentedControl
          ariaLabel={scopeLabel}
          options={WEBSITE_MODE_OPTIONS}
          value={mode}
          disabled={disabled}
          onChange={onMode}
          size="sm"
        />
      </div>

      {mode !== 'disabled' && (
        <div className={`grid grid-cols-1 gap-4 ${mode === 'allowlist' ? 'md:grid-cols-2' : ''}`}>
          {mode === 'allowlist' && (
            <div className="space-y-1.5">
              <label htmlFor={`${prefix}-domains`} className="block text-xs font-medium text-slate-700 dark:text-slate-300">
                允许域名
              </label>
              <textarea
                id={`${prefix}-domains`}
                aria-label={allowedLabel}
                value={allowed}
                rows={3}
                maxLength={16384}
                aria-invalid={errorField === `${prefix}-domains`}
                spellCheck={false}
                onChange={(event) => onAllowed(event.target.value)}
                placeholder={prefix === 'browser' ? 'console.example.com' : 'docs.python.org'}
                className={`${textareaClass} font-mono`}
              />
            </div>
          )}
          <div className="space-y-1.5">
            <label htmlFor={`${prefix}-denied`} className="block text-xs font-medium text-slate-700 dark:text-slate-300">
              拒绝域名（优先于允许规则）
            </label>
            <textarea
              id={`${prefix}-denied`}
              aria-label={deniedLabel}
              value={denied}
              rows={3}
              maxLength={16384}
              aria-invalid={errorField === `${prefix}-denied`}
              spellCheck={false}
              onChange={(event) => onDenied(event.target.value)}
              placeholder="填写不允许访问的域名，可留空"
              className={`${textareaClass} font-mono`}
            />
          </div>
        </div>
      )}

      {mode !== 'disabled' && (
        <p className="text-[11px] leading-5 text-slate-500 dark:text-slate-400">
          每行一个域名，可用 <code className="rounded bg-slate-100 px-1 py-0.5 font-mono text-[10px] dark:bg-slate-800">*.example.com</code> 匹配子域名；根域需单独填写。单独的 <code className="rounded bg-slate-100 px-1 py-0.5 font-mono text-[10px] dark:bg-slate-800">*</code> 表示所有公网，不会放开内网。
        </p>
      )}
    </div>
  )
}

type Props = {
  catalog: CapabilityCatalog
  draft: CapabilityDraft
  onChange: (draft: CapabilityDraft) => void
  page: SettingsPage
  onPageChange: (page: SettingsPage) => void
  disabled: boolean
  errorField: string
  defaultOpenDeployment?: boolean
  hideCapabilityWebLink?: boolean
  webSearchRef?: React.Ref<WebSearchSettingsCardHandle>
  onWebSearchDirtyChange?: (dirty: boolean) => void
  onSaveAllWebSearch?: () => Promise<void>
}

export function CapabilitySettings({
  catalog,
  draft,
  onChange,
  page,
  onPageChange,
  disabled,
  errorField,
  defaultOpenDeployment = false,
  hideCapabilityWebLink: _hideCapabilityWebLink = false,
  webSearchRef,
  onWebSearchDirtyChange,
  onSaveAllWebSearch,
}: Props) {
  const [advancedOpen, setAdvancedOpen] = useState(false)
  const [deploymentOpen, setDeploymentOpen] = useState(Boolean(defaultOpenDeployment))
  useEffect(() => {
    if (
      defaultOpenDeployment ||
      (errorField &&
        [
          'deployment-fake-ip',
          'local-model-ports',
          'private-model-hosts',
          'extension-trusted-networks',
          'extension-origins',
          'web-origins',
        ].includes(errorField))
    ) {
      setDeploymentOpen(true)
    }
  }, [defaultOpenDeployment, errorField])
  const selected = (id: string) => selectedCapability(catalog, draft, id)
  const webAvailable = catalog.capabilities.some((item) => item.id === 'web_fetch')
  const known = groups.flatMap((group) => group.ids)
  const extraIds = catalog.capabilities
    .filter((item) => !known.includes(item.id) && !NETWORK_MANAGED_CAP_IDS.has(item.id))
    .map((item) => item.id)
  const sections = [
    ...groups,
    ...(extraIds.length > 0 ? [{ title: '其他能力', hint: '平台扩展或新增能力开关', ids: extraIds }] : []),
  ]

  return (
    <>
      {/* 能力权限：按组拆为独立卡片 + 2 列 Switch 卡片网格 */}
      <section
        id="settings-panel-capabilities"
        role="tabpanel"
        aria-labelledby="settings-tab-capabilities"
        hidden={page !== 'capabilities'}
        className="space-y-4"
      >
        <div className="rounded-xl border border-slate-200/90 bg-white px-5 py-4 shadow-xs dark:border-slate-800 dark:bg-slate-900 flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-start gap-2.5">
            <span className="mt-0.5 flex h-7 w-7 shrink-0 items-center justify-center rounded-lg bg-blue-50 text-blue-600 dark:bg-blue-950/50 dark:text-blue-400">
              <ShieldCheck className="h-4 w-4" />
            </span>
            <div>
              <h3 className="text-sm font-semibold text-slate-900 dark:text-slate-100">全局能力开关</h3>
              <p className="mt-0.5 text-[11px] leading-5 text-slate-500 dark:text-slate-400">
                作用于当前认证范围内的所有智能体。停用依赖项会使相关能力不可用，已有用户权限和审批规则仍然有效。
              </p>
            </div>
          </div>
          <span className="rounded-md bg-slate-100 px-2 py-0.5 text-[10px] font-medium text-slate-600 dark:bg-slate-800 dark:text-slate-300">
            共 {catalog.capabilities.filter((c) => !NETWORK_MANAGED_CAP_IDS.has(c.id)).length} 项能力
          </span>
        </div>

        <fieldset disabled={disabled} aria-label="智能体能力管理" className="space-y-4">
          {sections.map((group) => {
            const items = catalog.capabilities.filter((item) => group.ids.includes(item.id))
            if (!items.length) return null
            return (
              <div
                key={group.title}
                className="rounded-xl border border-slate-200/90 bg-white p-5 shadow-xs dark:border-slate-800 dark:bg-slate-900 space-y-4"
              >
                <div className="border-b border-slate-100 pb-3 dark:border-slate-800">
                  <h4 className="text-xs font-semibold text-slate-900 dark:text-slate-100">{group.title}</h4>
                  <p className="mt-0.5 text-[11px] text-slate-500 dark:text-slate-400">{group.hint}</p>
                </div>

                <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
                  {items.map((item) => {
                    const isChecked = selected(item.id)
                    const missing = item.requires.filter((id) => !effectiveCapability(catalog, draft, id))
                    const hasMissingDep = isChecked && missing.length > 0
                    return (
                      <div
                        key={item.id}
                        className={`flex flex-col justify-between gap-2.5 rounded-xl border p-3.5 transition-colors ${
                          hasMissingDep
                            ? 'border-amber-300 bg-amber-50/40 dark:border-amber-800/80 dark:bg-amber-950/20'
                            : isChecked
                            ? 'border-slate-200 bg-slate-50/40 dark:border-slate-700/80 dark:bg-slate-950/40'
                            : 'border-slate-200/70 bg-white opacity-80 dark:border-slate-800 dark:bg-slate-900/60'
                        }`}
                      >
                        <div className="flex items-start justify-between gap-3">
                          <div className="min-w-0 space-y-1">
                            <div className="text-xs font-semibold text-slate-900 dark:text-slate-100">
                              {item.title}
                            </div>
                            <div className="flex flex-wrap gap-1">
                              {item.contexts.map((ctx) => (
                                <span
                                  key={ctx}
                                  className="rounded bg-slate-100 px-1.5 py-0.2 text-[10px] text-slate-500 dark:bg-slate-800 dark:text-slate-400"
                                >
                                  {contextLabels[ctx] || ctx}
                                </span>
                              ))}
                            </div>
                          </div>
                          <Switch
                            size="sm"
                            aria-label={item.title}
                            checked={isChecked}
                            disabled={disabled}
                            onCheckedChange={(checked) => {
                              const toggled = toggleCapability(catalog, draft, item.id, checked)
                              if (item.id === 'browser' && checked && toggled.browserPolicy.mode === 'disabled') {
                                onChange({
                                  ...toggled,
                                  browserPolicy: { ...toggled.browserPolicy, mode: 'allowlist' },
                                })
                              } else {
                                onChange(toggled)
                              }
                            }}
                          />
                        </div>

                        <p className="text-[11px] leading-5 text-slate-500 dark:text-slate-400">
                          {item.description}
                        </p>

                        {hasMissingDep && (
                          <p className="rounded-lg bg-amber-100/70 px-2 py-1 text-[11px] text-amber-800 dark:bg-amber-950/60 dark:text-amber-300">
                            依赖未启用：{missing.map((id) => catalog.capabilities.find((entry) => entry.id === id)?.title || id).join('、')}，此能力当前不可用。
                          </p>
                        )}
                      </div>
                    )
                  })}
                </div>
              </div>
            )
          })}
        </fieldset>

        {webAvailable && (
          <div className="rounded-xl border border-slate-200/90 bg-white px-5 py-3.5 shadow-xs dark:border-slate-800 dark:bg-slate-900 flex flex-wrap items-center justify-between gap-2">
            <p className="text-[11px] text-slate-500 dark:text-slate-400">
              联网搜索、网页读取与隔离浏览器的开关及域名策略已统一收拢至「网络访问」，避免两处重复配置。
            </p>
            <button
              type="button"
              onClick={() => onPageChange('web')}
              className="rounded text-xs font-medium text-blue-600 underline-offset-4 hover:underline focus-visible:outline-2 focus-visible:outline-blue-500 dark:text-blue-400 cursor-pointer"
            >
              前往网络访问管理 →
            </button>
          </div>
        )}
      </section>

      {/* 网络访问：拆为 3 张职责清晰的独立卡片 */}
      {webAvailable && (
        <section
          id="settings-panel-web"
          role="tabpanel"
          aria-labelledby="settings-tab-web"
          hidden={page !== 'web'}
          className="space-y-4"
        >
          {/* 卡片 1: 网页读取策略 */}
          <fieldset
            disabled={disabled}
            aria-label="网页访问策略"
            className="rounded-xl border border-slate-200/90 bg-white p-5 shadow-xs dark:border-slate-800 dark:bg-slate-900 space-y-4"
          >
            <div className="flex items-start gap-2.5 border-b border-slate-100 pb-3 dark:border-slate-800">
              <Globe className="mt-0.5 h-4 w-4 shrink-0 text-blue-600 dark:text-blue-400" />
              <div>
                <h4 className="text-xs font-semibold text-slate-900 dark:text-slate-100">网页读取策略</h4>
                <p className="mt-0.5 text-[11px] leading-5 text-slate-500 dark:text-slate-400">
                  按域名白名单或公开网页范围读取页面正文与 PDF，默认允许重定向并自动阻断私网地址，不携带账号凭据；关闭时保留已填规则。
                </p>
              </div>
            </div>

            <WebsiteFields
              prefix="web"
              mode={selected('web_fetch') ? draft.webPolicy.mode || 'allowlist' : 'disabled'}
              allowed={draft.domainText}
              denied={draft.deniedDomainText}
              errorField={errorField}
              disabled={disabled}
              onMode={(mode) =>
                onChange({
                  ...toggleCapability(catalog, draft, 'web_fetch', mode !== 'disabled'),
                  webPolicy: {
                    ...draft.webPolicy,
                    mode: mode === 'disabled' ? draft.webPolicy.mode : mode,
                  },
                })
              }
              onAllowed={(text) => onChange({ ...draft, domainText: text })}
              onDenied={(text) => onChange({ ...draft, deniedDomainText: text })}
            />

            <div className="border-t border-slate-100 pt-3 dark:border-slate-800">
              <button
                type="button"
                aria-expanded={advancedOpen}
                onClick={() => setAdvancedOpen((prev) => !prev)}
                className="flex w-full cursor-pointer items-center justify-between rounded-lg px-2 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50 dark:text-slate-300 dark:hover:bg-slate-800/60 transition-colors"
              >
                <span>高级限制（超时、响应大小与并发配额）</span>
                <ChevronDown
                  className={`h-4 w-4 text-slate-400 transition-transform duration-150 ${
                    advancedOpen ? 'rotate-180' : ''
                  }`}
                />
              </button>

              {advancedOpen && (
                <div className="mt-3 space-y-3 rounded-xl border border-slate-200/80 bg-slate-50/50 p-4 dark:border-slate-800 dark:bg-slate-950/40">
                  <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3">
                    {webLimits.map(([key, label, min, max]) => (
                      <div key={key}>
                        <label htmlFor={`web-${key}`} className="mb-1.5 block text-xs font-medium text-slate-700 dark:text-slate-300">
                          {label}
                        </label>
                        <input
                          id={`web-${key}`}
                          type="number"
                          aria-label={label}
                          min={min}
                          max={max}
                          step={1}
                          aria-invalid={errorField === `web-${key}`}
                          value={Number.isFinite(draft.webPolicy[key]) ? draft.webPolicy[key] : ''}
                          onChange={(event) =>
                            onChange({
                              ...draft,
                              webPolicy: { ...draft.webPolicy, [key]: event.target.valueAsNumber },
                            })
                          }
                          className={`${inputClass} font-mono`}
                        />
                      </div>
                    ))}
                    <div>
                      <label htmlFor="web-max_redirects" className="mb-1.5 block text-xs font-medium text-slate-700 dark:text-slate-300">
                        最大重定向跳数（0–3）
                      </label>
                      <input
                        id="web-max_redirects"
                        type="number"
                        aria-label="最大重定向跳数"
                        min={0}
                        max={3}
                        step={1}
                        aria-invalid={errorField === 'web-max_redirects'}
                        value={Number.isFinite(draft.webPolicy.max_redirects) ? draft.webPolicy.max_redirects : 0}
                        onChange={(event) =>
                          onChange({
                            ...draft,
                            webPolicy: { ...draft.webPolicy, max_redirects: Number.isFinite(event.target.valueAsNumber) ? event.target.valueAsNumber : 0 },
                          })
                        }
                        className={`${inputClass} font-mono`}
                      />
                    </div>
                  </div>
                  <div className="flex items-center justify-between gap-3 rounded-lg border border-slate-200/80 bg-white px-3 py-2.5 dark:border-slate-800 dark:bg-slate-900">
                    <div>
                      <div className="text-xs font-medium text-slate-700 dark:text-slate-200">允许 gzip / deflate 压缩响应</div>
                      <div className="text-[11px] text-slate-500 dark:text-slate-400">开启后流式解压并强制校验解压后大小不超过响应字节上限（防压缩炸弹）。</div>
                    </div>
                    <Switch
                      id="web-allow_compression"
                      aria-label="允许 gzip/deflate 压缩响应"
                      checked={Boolean(draft.webPolicy.allow_compression)}
                      disabled={disabled}
                      onCheckedChange={(checked) =>
                        onChange({
                          ...draft,
                          webPolicy: { ...draft.webPolicy, allow_compression: checked },
                        })
                      }
                    />
                  </div>
                  <div className="flex items-center justify-between gap-3 rounded-lg border border-slate-200/80 bg-white px-3 py-2.5 dark:border-slate-800 dark:bg-slate-900">
                    <div>
                      <div className="text-xs font-medium text-slate-700 dark:text-slate-200">允许 HTTP 80 明文网页</div>
                      <div className="text-[11px] text-slate-500 dark:text-slate-400">默认仅走 HTTPS 443；开启后仍强制执行 DNS 固定与禁私网/元数据校验。</div>
                    </div>
                    <Switch
                      id="web-allow_http"
                      aria-label="允许 HTTP 80 明文网页"
                      checked={Boolean(draft.webPolicy.allow_http)}
                      disabled={disabled}
                      onCheckedChange={(checked) =>
                        onChange({
                          ...draft,
                          webPolicy: { ...draft.webPolicy, allow_http: checked },
                        })
                      }
                    />
                  </div>
                  <p className="text-[11px] leading-5 text-slate-500 dark:text-slate-400">
                    配额跨服务进程共享，认证范围和用户同时计数。自然分钟窗口；同一数据库硬上限为 8 个并发、240 次/分钟。
                  </p>
                </div>
              )}
            </div>
          </fieldset>

          {/* 联网搜索策略 */}
          {catalog.capabilities.some((item) => item.id === 'web_search') && (
            <WebSearchSettingsCard
              ref={webSearchRef}
              enabled={selected('web_search')}
              disabled={disabled}
              onDirtyChange={onWebSearchDirtyChange}
              onSaveAll={onSaveAllWebSearch}
              onToggleEnabled={(checked) => onChange(toggleCapability(catalog, draft, 'web_search', checked))}
            />
          )}

          {/* 卡片 2: OpenAPI、技能来源与 MCP HTTP 出站 */}
          <fieldset
            disabled={disabled}
            aria-label="扩展网络访问策略"
            className="rounded-xl border border-slate-200/90 bg-white p-5 shadow-xs dark:border-slate-800 dark:bg-slate-900 space-y-4"
          >
            <div className="flex items-start gap-2.5 border-b border-slate-100 pb-3 dark:border-slate-800">
              <Plug className="mt-0.5 h-4 w-4 shrink-0 text-indigo-600 dark:text-indigo-400" />
              <div>
                <h4 className="text-xs font-semibold text-slate-900 dark:text-slate-100">
                  外部接口与扩展出站
                </h4>
                <p className="mt-0.5 text-[11px] leading-5 text-slate-500 dark:text-slate-400">
                  适用于内部服务 OpenAPI 导入与调用、技能发现/下载、MCP HTTP 连接及其授权服务；stdio 容器网络由启动模板控制。
                </p>
              </div>
            </div>

            <WebsiteFields
              prefix="extension"
              mode={draft.extensionPolicy.mode}
              allowed={draft.extensionAllowedText}
              denied={draft.extensionDeniedText}
              errorField={errorField}
              disabled={disabled}
              onMode={(mode) =>
                onChange({ ...draft, extensionPolicy: { ...draft.extensionPolicy, mode } })
              }
              onAllowed={(text) => onChange({ ...draft, extensionAllowedText: text })}
              onDenied={(text) => onChange({ ...draft, extensionDeniedText: text })}
            />
          </fieldset>

          {/* 卡片 3: 部署级私网例外与代理兼容 */}
          {draft.deploymentPolicy && (
            <div className="rounded-xl border border-slate-200/90 bg-white shadow-xs dark:border-slate-800 dark:bg-slate-900 overflow-hidden">
              <button
                type="button"
                aria-expanded={deploymentOpen}
                onClick={() => setDeploymentOpen((prev) => !prev)}
                className="flex w-full cursor-pointer items-center justify-between gap-3 px-5 py-4 text-left hover:bg-slate-50/70 dark:hover:bg-slate-800/40 transition-colors"
              >
                <div className="flex items-start gap-2.5 min-w-0">
                  <Shield className="mt-0.5 h-4 w-4 shrink-0 text-emerald-600 dark:text-emerald-400" />
                  <div className="min-w-0">
                    <h4 className="text-xs font-semibold text-slate-900 dark:text-slate-100">
                      内网例外与代理兼容
                    </h4>
                    <p className="mt-0.5 text-[11px] leading-5 text-slate-500 dark:text-slate-400">
                      影响当前部署中的所有认证范围。仅为可信内网服务或代理映射批准准确来源；云元数据地址始终拒绝。
                    </p>
                  </div>
                </div>
                <ChevronDown
                  className={`h-4 w-4 shrink-0 text-slate-400 transition-transform duration-150 ${
                    deploymentOpen ? 'rotate-180' : ''
                  }`}
                />
              </button>

              {deploymentOpen && (
                <fieldset
                  disabled={disabled}
                  className="space-y-4 border-t border-slate-100 p-5 dark:border-slate-800"
                >
                  {(() => {
                    const fakeIpSource = draft.deploymentPolicy!.sources.allow_proxy_fake_ip || 'default'
                    const fakeIpLocked = fakeIpSource === 'environment' || fakeIpSource === 'file'
                    return (
                      <div className="flex items-start justify-between gap-4 rounded-xl border border-slate-200/80 bg-slate-50/60 p-3.5 dark:border-slate-800 dark:bg-slate-950/40">
                        <div className="min-w-0 flex-1">
                          <label htmlFor="deployment-fake-ip" className="block text-xs font-semibold text-slate-800 dark:text-slate-100">
                            允许本机透明代理 Fake-IP 网段（198.18.0.0/15）
                          </label>
                          <p className="mt-1 text-[11px] leading-5 text-slate-500 dark:text-slate-400">
                            {fakeIpLocked
                              ? `由${fakeIpSource === 'environment' ? '环境变量 NOVA_STUDIO_ALLOW_PROXY_FAKE_IP ' : '部署配置文件'}锁定。`
                              : '适用于本机开启 Clash / Surge / Mihomo TUN Fake-IP 模式后按域名发起的 HTTPS 请求。开启后仍严格禁止 127.0.0.1、内网私有段与云元数据地址。'}
                          </p>
                        </div>
                        <Switch
                          id="deployment-fake-ip"
                          checked={draft.allowProxyFakeIp}
                          disabled={disabled || fakeIpLocked}
                          aria-invalid={errorField === 'deployment-fake-ip'}
                          onCheckedChange={(checked) => onChange({ ...draft, allowProxyFakeIp: checked })}
                        />
                      </div>
                    )
                  })()}

                  {(() => {
                    const portsSource = draft.deploymentPolicy!.sources.local_model_allowed_ports || 'default'
                    const portsLocked = portsSource === 'environment' || portsSource === 'file'
                    return (
                      <div className="space-y-1.5">
                        <div className="flex flex-wrap items-center gap-2">
                          <label htmlFor="local-model-ports" className="text-xs font-medium text-slate-700 dark:text-slate-300">
                            本地模型端口白名单
                          </label>
                          {portsLocked && (
                            <span className="rounded bg-amber-100 px-1.5 py-0.5 text-[10px] font-medium text-amber-800 dark:bg-amber-900/40 dark:text-amber-300">
                              {portsSource === 'environment' ? '环境变量锁定' : '配置文件锁定'}
                            </span>
                          )}
                        </div>
                        <input
                          id="local-model-ports"
                          type="text"
                          value={draft.localModelAllowedPorts}
                          readOnly={portsLocked}
                          disabled={portsLocked || disabled}
                          aria-invalid={errorField === 'local-model-ports'}
                          spellCheck={false}
                          onChange={(event) => onChange({ ...draft, localModelAllowedPorts: event.target.value })}
                          placeholder="例如 3245, 8317, 11434 或填 * 放行全部非特权端口（留空使用环境默认策略）"
                          className={`${inputClass} font-mono ${portsLocked ? 'bg-slate-50 dark:bg-slate-900' : ''}`}
                        />
                        <p className="text-[11px] leading-5 text-slate-500 dark:text-slate-400">
                          {portsLocked
                            ? `由${portsSource === 'environment' ? '环境变量 NOVA_STUDIO_LOCAL_MODEL_ALLOWED_PORTS ' : '部署配置文件'}锁定，在对应来源修改。`
                            : '本地开发免鉴权模式默认放行所有非特权端口（自动拦截 22/3306/5432/6379 等高危基础设施端口）；生产或开启鉴权后默认仅放行常用模型端口，可在此随时追加且无需重启。'}
                        </p>
                      </div>
                    )
                  })()}

                  {(() => {
                    const hostsSource = draft.deploymentPolicy!.sources.private_model_hosts || 'default'
                    const hostsLocked = hostsSource === 'environment' || hostsSource === 'file'
                    return (
                      <div className="space-y-1.5">
                        <div className="flex flex-wrap items-center gap-2">
                          <label htmlFor="private-model-hosts" className="text-xs font-medium text-slate-700 dark:text-slate-300">
                            内网模型、联网搜索与链路追踪私有主机
                          </label>
                          {hostsLocked && (
                            <span className="rounded bg-amber-100 px-1.5 py-0.5 text-[10px] font-medium text-amber-800 dark:bg-amber-900/40 dark:text-amber-300">
                              {hostsSource === 'environment' ? '环境变量锁定' : '配置文件锁定'}
                            </span>
                          )}
                        </div>
                        <textarea
                          id="private-model-hosts"
                          value={draft.privateModelHostsText}
                          readOnly={hostsLocked}
                          disabled={hostsLocked || disabled}
                          aria-invalid={errorField === 'private-model-hosts'}
                          rows={2}
                          maxLength={8192}
                          spellCheck={false}
                          onChange={(event) => onChange({ ...draft, privateModelHostsText: event.target.value })}
                          placeholder={'10.0.1.5\n192.168.1.0/24\nvllm.corp.local'}
                          className={`${textareaClass} font-mono ${hostsLocked ? 'bg-slate-50 dark:bg-slate-900' : ''}`}
                        />
                        <p className="text-[11px] leading-5 text-slate-500 dark:text-slate-400">
                          {hostsLocked
                            ? `由${hostsSource === 'environment' ? '环境变量 NOVA_STUDIO_ALLOW_PRIVATE_MODEL_HOSTS / ALLOW_PRIVATE_MODEL_HOSTS ' : '部署配置文件'}锁定，在对应来源修改。`
                            : '用于放行内网自建 vLLM、Ollama、SearXNG、OTLP 或 Langfuse；每行一个 IP、CIDR 或准确域名（不含协议与端口），仍严格禁止云元数据与环回地址。'}
                        </p>
                      </div>
                    )
                  })()}

                  {(() => {
                    const trustedSource = draft.deploymentPolicy!.sources.extension_trusted_networks || 'default'
                    const trustedLocked = trustedSource === 'environment' || trustedSource === 'file'
                    return (
                      <div className="space-y-1.5">
                        <div className="flex flex-wrap items-center gap-2">
                          <label htmlFor="extension-trusted-networks" className="text-xs font-medium text-slate-700 dark:text-slate-300">
                            可信内网网段与域名后缀（批量放行内部 OpenAPI / MCP / 私有化 IM）
                          </label>
                          {trustedLocked && (
                            <span className="rounded bg-amber-100 px-1.5 py-0.5 text-[10px] font-medium text-amber-800 dark:bg-amber-900/40 dark:text-amber-300">
                              {trustedSource === 'environment' ? '环境变量锁定' : '配置文件锁定'}
                            </span>
                          )}
                        </div>
                        <textarea
                          id="extension-trusted-networks"
                          value={draft.extensionTrustedNetworksText}
                          readOnly={trustedLocked}
                          disabled={trustedLocked || disabled}
                          aria-invalid={errorField === 'extension-trusted-networks'}
                          rows={3}
                          maxLength={8192}
                          spellCheck={false}
                          onChange={(event) => onChange({ ...draft, extensionTrustedNetworksText: event.target.value })}
                          placeholder={'10.0.0.0/8\n172.16.0.0/12\n192.168.0.0/16\n*.corp.internal\n*.svc.cluster.local'}
                          className={`${textareaClass} font-mono ${trustedLocked ? 'bg-slate-50 dark:bg-slate-900' : ''}`}
                        />
                        <p className="text-[11px] leading-5 text-slate-500 dark:text-slate-400">
                          {trustedLocked
                            ? `由${trustedSource === 'environment' ? '环境变量 NOVA_STUDIO_EXTENSION_TRUSTED_NETWORKS ' : '部署配置文件'}锁定，在对应来源修改。`
                            : '适合企业内网部署：一次放行网段或域名后缀下的 HTTP/HTTPS 业务接口、MCP 服务与私有化 IM（无需逐条登记）。仍严格禁止公网 CIDR、云元数据、环回地址、高危基础设施端口（22/3306/5432/6379 等）及显式黑名单域名；不影响 web_fetch 与隔离浏览器。'}
                        </p>
                      </div>
                    )
                  })()}

                  <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
                    {([
                      ['extension_private_origins', 'extension-origins', 'OpenAPI、技能、MCP 与私有化 IM 的准确来源', draft.extensionOriginText, 'extensionOriginText', 'http://127.0.0.1:8080\nhttps://internal.example.com'],
                      ['web_private_origins', 'web-origins', '网页读取的准确来源', draft.webOriginText, 'webOriginText', 'https://service.example.com'],
                    ] as const).map(([key, id, label, value, draftKey, placeholder]) => {
                      const source = draft.deploymentPolicy!.sources[key]
                      const locked = source === 'environment' || source === 'file'
                      return (
                        <div key={id} className="space-y-1.5">
                          <label htmlFor={id} className="block text-xs font-medium text-slate-700 dark:text-slate-300">
                            {label}
                          </label>
                          <textarea
                            id={id}
                            value={value}
                            readOnly={locked}
                            aria-invalid={errorField === id}
                            rows={3}
                            maxLength={16384}
                            spellCheck={false}
                            onChange={(event) => onChange({ ...draft, [draftKey]: event.target.value })}
                            placeholder={placeholder}
                            className={`${textareaClass} font-mono ${locked ? 'bg-slate-50 dark:bg-slate-900' : ''}`}
                          />
                          <p className="text-[11px] leading-5 text-slate-500 dark:text-slate-400">
                            {locked
                              ? `由${source === 'environment' ? '环境变量' : '部署配置文件'}锁定，在对应来源修改。`
                              : '每行一个 scheme://主机[:端口]，不填写路径或通配符；保存后持续生效。'}
                          </p>
                        </div>
                      )
                    })}
                  </div>

                  {draft.deploymentPolicy.proxy && (
                    <p className="text-[11px] break-all text-slate-500 dark:text-slate-400">
                      扩展代理：<span className="font-mono">{draft.deploymentPolicy.proxy}</span>（部署配置）
                    </p>
                  )}
                </fieldset>
              )}
            </div>
          )}

          {/* Browser Sandbox Egress Policy Card */}
          {catalog.capabilities.some((item) => item.id === 'browser') && (
            <div className="rounded-xl border border-slate-200/90 bg-white p-5 shadow-xs dark:border-slate-800 dark:bg-slate-900 space-y-4">
              <div className="flex flex-wrap items-start justify-between gap-3 border-b border-slate-100 pb-3 dark:border-slate-800">
                <div className="flex items-start gap-2.5">
                  <Globe className="mt-0.5 h-4 w-4 shrink-0 text-blue-600 dark:text-blue-400" />
                  <div>
                    <h4 className="text-xs font-semibold text-slate-900 dark:text-slate-100">
                      隔离浏览器访问策略
                    </h4>
                    <p className="mt-0.5 text-[11px] text-slate-500 dark:text-slate-400">
                      独立 Chromium 容器仅经宿主 Egress 代理出网（DNS 固定 + 禁私网/元数据），与无网 Python 沙箱完全隔离。
                    </p>
                  </div>
                </div>
                <div className="inline-flex items-center gap-2 text-[11px] text-slate-600 dark:text-slate-300">
                  <span>启用</span>
                  <Switch
                    id="browser-cap-enabled"
                    aria-label="启用隔离浏览器沙箱"
                    checked={selectedCapability(catalog, draft, 'browser')}
                    disabled={disabled}
                    onCheckedChange={(checked) => {
                      const toggled = toggleCapability(catalog, draft, 'browser', checked)
                      onChange({
                        ...toggled,
                        browserPolicy: {
                          ...toggled.browserPolicy,
                          mode: checked && toggled.browserPolicy.mode === 'disabled' ? 'allowlist' : toggled.browserPolicy.mode,
                        },
                      })
                    }}
                  />
                </div>
              </div>

              <fieldset disabled={disabled} className="space-y-4">
                <WebsiteFields
                  prefix="browser"
                  mode={draft.browserPolicy.mode || 'disabled'}
                  allowed={draft.browserAllowedText}
                  denied={draft.browserDeniedText}
                  errorField={errorField}
                  disabled={disabled}
                  onMode={(mode) =>
                    onChange({
                      ...draft,
                      browserPolicy: { ...draft.browserPolicy, mode },
                    })
                  }
                  onAllowed={(text) => onChange({ ...draft, browserAllowedText: text })}
                  onDenied={(text) => onChange({ ...draft, browserDeniedText: text })}
                />

                <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
                  <label className="flex items-center justify-between gap-2 rounded-lg border border-slate-200/80 bg-slate-50/60 px-3 py-2 text-xs dark:border-slate-800 dark:bg-slate-950/40 cursor-pointer">
                    <span className="text-slate-700 dark:text-slate-200">允许 HTTP 80 明文网站</span>
                    <Switch
                      id="browser-allow_http"
                      size="sm"
                      checked={draft.browserPolicy.allow_http !== false}
                      disabled={disabled}
                      onCheckedChange={(checked) =>
                        onChange({ ...draft, browserPolicy: { ...draft.browserPolicy, allow_http: checked } })
                      }
                    />
                  </label>
                  <label className="flex items-center justify-between gap-2 rounded-lg border border-slate-200/80 bg-slate-50/60 px-3 py-2 text-xs dark:border-slate-800 dark:bg-slate-950/40 cursor-pointer">
                    <span className="text-slate-700 dark:text-slate-200">允许点击与输入交互</span>
                    <Switch
                      size="sm"
                      checked={Boolean(draft.browserPolicy.allow_interactions)}
                      disabled={disabled}
                      onCheckedChange={(checked) =>
                        onChange({ ...draft, browserPolicy: { ...draft.browserPolicy, allow_interactions: checked } })
                      }
                    />
                  </label>
                  <label className="flex items-center justify-between gap-2 rounded-lg border border-slate-200/80 bg-slate-50/60 px-3 py-2 text-xs dark:border-slate-800 dark:bg-slate-950/40 cursor-pointer">
                    <span className="text-slate-700 dark:text-slate-200">写操作前截图审批</span>
                    <Switch
                      size="sm"
                      checked={Boolean(draft.browserPolicy.require_approval_for_writes)}
                      disabled={disabled}
                      onCheckedChange={(checked) =>
                        onChange({ ...draft, browserPolicy: { ...draft.browserPolicy, require_approval_for_writes: checked } })
                      }
                    />
                  </label>
                  <label className="flex items-center justify-between gap-2 rounded-lg border border-slate-200/80 bg-slate-50/60 px-3 py-2 text-xs dark:border-slate-800 dark:bg-slate-950/40 cursor-pointer">
                    <span className="text-slate-700 dark:text-slate-200">允许下载至隔离区</span>
                    <Switch
                      size="sm"
                      checked={Boolean(draft.browserPolicy.allow_downloads)}
                      disabled={disabled}
                      onCheckedChange={(checked) =>
                        onChange({ ...draft, browserPolicy: { ...draft.browserPolicy, allow_downloads: checked } })
                      }
                    />
                  </label>
                </div>

                <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
                  <div>
                    <label htmlFor="browser-max-sec" className="mb-1 block text-[11px] font-medium text-slate-600 dark:text-slate-300">
                      单会话超时（秒）
                    </label>
                    <input
                      id="browser-max-sec"
                      type="number"
                      min={30}
                      max={600}
                      value={draft.browserPolicy.max_session_seconds}
                      onChange={(e) =>
                        onChange({
                          ...draft,
                          browserPolicy: { ...draft.browserPolicy, max_session_seconds: Number(e.target.value) || 120 },
                        })
                      }
                      className={inputClass}
                    />
                    <span className="mt-1 block text-[10px] text-slate-400">
                      仅用于非保活/单次子任务；跨轮对话空闲保活在「系统配置 → 沙箱环境」调整。
                    </span>
                  </div>
                  <div>
                    <label htmlFor="browser-max-pages" className="mb-1 block text-[11px] font-medium text-slate-600 dark:text-slate-300">
                      单会话最大页面数
                    </label>
                    <input
                      id="browser-max-pages"
                      type="number"
                      min={1}
                      max={50}
                      value={draft.browserPolicy.max_pages_per_session}
                      onChange={(e) =>
                        onChange({
                          ...draft,
                          browserPolicy: { ...draft.browserPolicy, max_pages_per_session: Number(e.target.value) || 10 },
                        })
                      }
                      className={inputClass}
                    />
                  </div>
                  <div>
                    <label htmlFor="browser-max-conns" className="mb-1 block text-[11px] font-medium text-slate-600 dark:text-slate-300">
                      最大并发连接数
                    </label>
                    <input
                      id="browser-max-conns"
                      type="number"
                      min={8}
                      max={256}
                      value={draft.browserPolicy.max_concurrent_connections}
                      onChange={(e) =>
                        onChange({
                          ...draft,
                          browserPolicy: {
                            ...draft.browserPolicy,
                            max_concurrent_connections: e.target.value === '' ? 64 : Number(e.target.value),
                          },
                        })
                      }
                      className={inputClass}
                    />
                    <span className="mt-1 block text-[10px] text-slate-400">
                      保护宿主机代理，连接关闭即释放，不限浏览页数
                    </span>
                  </div>
                  <div>
                    <label htmlFor="browser-per-host-rpm" className="mb-1 block text-[11px] font-medium text-slate-600 dark:text-slate-300">
                      单域名防洪上限（次/分）
                    </label>
                    <input
                      id="browser-per-host-rpm"
                      type="number"
                      min={0}
                      max={2000}
                      value={draft.browserPolicy.per_host_requests_per_minute}
                      onChange={(e) =>
                        onChange({
                          ...draft,
                          browserPolicy: {
                            ...draft.browserPolicy,
                            per_host_requests_per_minute: e.target.value === '' ? 0 : Number(e.target.value),
                          },
                        })
                      }
                      className={inputClass}
                    />
                    <span className="mt-1 block text-[10px] text-slate-400">
                      仅防高频轰炸同一域名，0 表示不限
                    </span>
                  </div>
                  <div>
                    <label htmlFor="browser-max-egress-mb" className="mb-1 block text-[11px] font-medium text-slate-600 dark:text-slate-300">
                      单会话流量上限（MB）
                    </label>
                    <input
                      id="browser-max-egress-mb"
                      type="number"
                      min={0}
                      max={2048}
                      value={draft.browserPolicy.max_egress_mb}
                      onChange={(e) =>
                        onChange({
                          ...draft,
                          browserPolicy: {
                            ...draft.browserPolicy,
                            max_egress_mb: e.target.value === '' ? 0 : Number(e.target.value),
                          },
                        })
                      }
                      className={inputClass}
                    />
                    <span className="mt-1 block text-[10px] text-slate-400">
                      防止异常大流量外泄，0 表示不限
                    </span>
                  </div>
                </div>
              </fieldset>
            </div>
          )}
        </section>
      )}

      {!webAvailable && (
        <section
          id="settings-panel-web"
          role="tabpanel"
          aria-labelledby="settings-tab-web"
          hidden={page !== 'web'}
          className="rounded-xl border border-slate-200/90 bg-white p-5 shadow-xs dark:border-slate-800 dark:bg-slate-900"
        >
          <h3 className="text-sm font-semibold text-slate-900 dark:text-slate-100">网络访问</h3>
          <p className="mt-1.5 text-xs leading-5 text-slate-500 dark:text-slate-400">
            当前服务尚未部署网页读取能力。请先完成服务版本升级，再配置访问权限。
          </p>
        </section>
      )}
    </>
  )
}
