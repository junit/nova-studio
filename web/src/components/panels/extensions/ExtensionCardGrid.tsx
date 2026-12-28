import React from 'react'
import {
  AlertCircle,
  ChevronRight,
  Edit3,
  FolderOpen,
  Plug,
  Plus,
  Trash2,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Switch } from '@/components/ui/switch'
import { type ExtAsset, extAuthLabel, extTransportLabel, skillBadgeColor } from './types'

interface Props {
  kind: 'mcp' | 'skill_package'
  items: ExtAsset[]
  togglingId: string
  canManageTemplates?: boolean
  onAdd: () => void
  onEdit: (asset: ExtAsset, initialStep?: 1 | 2) => void
  onClone?: (asset: ExtAsset) => void
  onDelete: (asset: ExtAsset) => void
  onToggleEnabled: (asset: ExtAsset) => void
  onBrowseFiles?: (asset: ExtAsset) => void
}

function skillInitial(name: string): string {
  const trimmed = String(name || '').trim()
  return trimmed ? trimmed.slice(0, 1).toUpperCase() : 'S'
}

export const ExtensionCardGrid: React.FC<Props> = ({
  kind,
  items,
  togglingId,
  canManageTemplates = false,
  onAdd,
  onEdit,
  onClone,
  onDelete,
  onToggleEnabled,
  onBrowseFiles,
}) => {
  const isMcp = kind === 'mcp'

  if (items.length === 0) {
    return (
      <div className="p-4">
        <div className="grid grid-cols-1 gap-3.5 md:grid-cols-2 xl:grid-cols-3">
          <button
            type="button"
            onClick={onAdd}
            className="flex min-h-[156px] flex-col items-center justify-center gap-2 rounded-xl border-2 border-dashed border-slate-200 bg-slate-50/40 p-5 text-center transition-colors hover:border-blue-400 hover:bg-blue-50/30 dark:border-slate-700 dark:bg-slate-950/30 dark:hover:border-blue-500/70 dark:hover:bg-blue-950/20 cursor-pointer"
          >
            <span className="flex h-9 w-9 items-center justify-center rounded-xl bg-blue-50 text-blue-600 dark:bg-blue-950/60 dark:text-blue-300">
              <Plus className="h-4 w-4" />
            </span>
            <span className="text-xs font-semibold text-slate-700 dark:text-slate-200">
              {isMcp ? '添加 MCP 服务' : '添加技能包'}
            </span>
            <span className="max-w-[240px] text-[11px] leading-4 text-slate-400">
              {isMcp
                ? '添加外部 MCP 服务后，可在各智能体中按需挂载。'
                : '上传 ZIP 或编写 SKILL.md，可在各智能体中按需启用。'}
            </span>
          </button>
        </div>
      </div>
    )
  }

  return (
    <div className="grid grid-cols-1 gap-3.5 p-4 md:grid-cols-2 xl:grid-cols-3">
      {items.map((asset) => {
        const desc = isMcp
          ? String(asset.config?.usage_instructions || asset.config?.description || '').replace(/\s+/g, ' ').trim()
          : String(asset.config?.description || '').replace(/\s+/g, ' ').trim()
        const hasSynced = Boolean(asset.catalog?.synced_at)
        const toolCount = hasSynced && typeof asset.catalog?.tool_count === 'number' ? asset.catalog.tool_count : null
        const stale = hasSynced && Boolean(asset.catalog?.stale)
        const serverVersion = String(asset.catalog?.server_version || '').trim()
        const isOAuth = isMcp && asset.config?.auth_type === 'oauth'
        const oauthAuthorized = Boolean(asset.credentials?.['oauth.tokens']?.configured)
        const hasUsageInstructions = Boolean(String(asset.config?.usage_instructions || '').trim())
        const enabled = isMcp ? asset.enabled : Boolean(asset.install?.enabled)
        const canToggle = isMcp ? asset.owned : Boolean(asset.enabled || asset.install?.enabled)
        const canDelete = asset.owned || (asset.visibility === 'shared' && canManageTemplates)
        const skillStatusLabel = !asset.enabled ? '已停用' : enabled ? '已安装' : '待安装'
        const skillStatusClass = !asset.enabled
          ? 'bg-slate-100 text-slate-500 dark:bg-slate-800 dark:text-slate-400'
          : enabled
          ? 'bg-emerald-50 text-emerald-700 dark:bg-emerald-950/50 dark:text-emerald-300'
          : 'bg-amber-50 text-amber-700 dark:bg-amber-950/50 dark:text-amber-300'

        return (
          <article
            key={asset.id}
            className="group flex min-h-[156px] flex-col justify-between gap-3 rounded-xl border border-slate-200/90 bg-white p-4 shadow-2xs transition-all hover:border-slate-300 hover:shadow-sm dark:border-slate-800 dark:bg-slate-900 dark:hover:border-slate-700"
          >
            {/* Card Header */}
            <div className="space-y-2.5">
              <div className="flex items-start justify-between gap-2.5">
                <div className="flex min-w-0 flex-1 items-start gap-2.5">
                  <div
                    className={`flex h-9 w-9 shrink-0 items-center justify-center rounded-xl text-sm font-bold ${
                      isMcp
                        ? 'bg-slate-100 text-slate-600 dark:bg-slate-800 dark:text-slate-300'
                        : skillBadgeColor(asset.name)
                    }`}
                  >
                    {isMcp ? <Plug className="h-4 w-4" /> : skillInitial(asset.name)}
                  </div>
                  <div className="min-w-0 flex-1 space-y-1">
                    <button
                      type="button"
                      onClick={() => onEdit(asset, 1)}
                      className={`block max-w-full truncate text-left text-xs font-semibold hover:text-blue-600 dark:hover:text-blue-400 cursor-pointer ${
                        enabled
                          ? 'text-slate-900 dark:text-slate-100'
                          : 'text-slate-400 dark:text-slate-500'
                      }`}
                      title={asset.name}
                    >
                      {asset.name}
                    </button>
                    <div className="flex flex-wrap items-center gap-1">
                      <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] text-slate-600 dark:bg-slate-800 dark:text-slate-300">
                        {asset.visibility === 'shared' ? '共享模板' : '个人'}
                      </span>
                      {isMcp ? (
                        <>
                          <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] font-mono text-slate-600 dark:bg-slate-800 dark:text-slate-300">
                            {extTransportLabel(asset)}
                          </span>
                          <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] text-slate-600 dark:bg-slate-800 dark:text-slate-300">
                            {extAuthLabel(asset)}
                          </span>
                          {isOAuth && asset.owned && (
                            <button
                              type="button"
                              onClick={() => onEdit(asset, 1)}
                              className={`rounded px-1.5 py-0.5 text-[10px] font-medium cursor-pointer ${
                                oauthAuthorized
                                  ? 'bg-emerald-50 text-emerald-700 hover:bg-emerald-100 dark:bg-emerald-950/50 dark:text-emerald-300'
                                  : 'bg-amber-50 text-amber-700 hover:bg-amber-100 dark:bg-amber-950/50 dark:text-amber-300'
                              }`}
                              title={oauthAuthorized ? '已完成 OAuth 授权，点击管理' : '尚未完成 OAuth 授权，点击前往授权'}
                            >
                              {oauthAuthorized ? '已授权' : '待授权'}
                            </button>
                          )}
                        </>
                      ) : (
                        <span className={`rounded px-1.5 py-0.5 text-[10px] font-medium ${skillStatusClass}`}>
                          {skillStatusLabel}
                        </span>
                      )}
                    </div>
                  </div>
                </div>

                <div
                  className="mt-0.5 shrink-0"
                  title={
                    !canToggle
                      ? isMcp
                        ? '共享模板不可直接开关，可创建个人连接'
                        : '此技能包已被停用'
                      : isMcp
                      ? enabled
                        ? '点击停用'
                        : '点击启用'
                      : enabled
                      ? '点击卸载个人安装'
                      : '点击安装最新版本并启用'
                  }
                >
                  <Switch
                    size="sm"
                    aria-label={`启用 ${asset.name}`}
                    checked={enabled}
                    disabled={!canToggle || togglingId === asset.id}
                    onCheckedChange={() => onToggleEnabled(asset)}
                  />
                </div>
              </div>

              {/* Card Description */}
              <div className="min-h-[2.25rem]">
                {desc ? (
                  <p className="line-clamp-2 text-[11px] leading-[1.125rem] text-slate-500 dark:text-slate-400" title={desc}>
                    {desc}
                  </p>
                ) : (
                  <button
                    type="button"
                    onClick={() => onEdit(asset, isMcp ? 2 : 1)}
                    className="inline-flex items-center gap-1 text-[11px] text-slate-400 hover:text-blue-600 dark:hover:text-blue-400 cursor-pointer"
                  >
                    <Plus className="h-3 w-3" />
                    <span>{isMcp ? '补充给智能体的使用说明' : '查看技能内容与说明'}</span>
                  </button>
                )}
              </div>
            </div>

            {/* Card Footer */}
            <div className="flex flex-wrap items-center justify-between gap-2 border-t border-slate-100 pt-2.5 dark:border-slate-800/80">
              <div className="flex min-w-0 items-center gap-1.5">
                {isMcp ? (
                  <>
                    <button
                      type="button"
                      onClick={() => onEdit(asset, 2)}
                      className={`inline-flex h-7 items-center gap-1 rounded-lg px-2 text-[11px] font-medium cursor-pointer ${
                        stale
                          ? 'bg-amber-50 text-amber-700 hover:bg-amber-100 dark:bg-amber-950/50 dark:text-amber-300'
                          : toolCount === null
                          ? 'bg-slate-100 text-slate-500 hover:bg-slate-200 dark:bg-slate-800 dark:text-slate-400'
                          : 'bg-blue-50 text-blue-700 hover:bg-blue-100 dark:bg-blue-950/50 dark:text-blue-300'
                      }`}
                    >
                      {stale && <AlertCircle className="h-3 w-3" />}
                      <span>
                        {toolCount === null ? '待同步工具' : `${toolCount} 个工具`}
                        {stale ? ' · 待更新' : ''}
                      </span>
                      <ChevronRight className="h-3 w-3" />
                    </button>
                    {serverVersion && (
                      <span className="truncate rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] text-slate-500 dark:bg-slate-800 dark:text-slate-400" title={`服务版本 ${serverVersion}`}>
                        v{serverVersion}
                      </span>
                    )}
                    {!hasUsageInstructions && Boolean(desc) && (
                      <button
                        type="button"
                        onClick={() => onEdit(asset, 2)}
                        title="补充给智能体的使用说明"
                        className="rounded-md bg-amber-50 px-1.5 py-0.5 text-[10px] font-medium text-amber-700 hover:bg-amber-100 dark:bg-amber-950/50 dark:text-amber-300 cursor-pointer"
                      >
                        缺说明
                      </button>
                    )}
                  </>
                ) : (
                  <button
                    type="button"
                    onClick={() => onEdit(asset, 1)}
                    className="inline-flex h-7 items-center gap-1 rounded-lg bg-slate-100 px-2 text-[11px] font-medium text-slate-600 hover:bg-slate-200 dark:bg-slate-800 dark:text-slate-300 cursor-pointer"
                  >
                    <span>管理版本</span>
                    <ChevronRight className="h-3 w-3" />
                  </button>
                )}
              </div>

              <div className="flex shrink-0 items-center gap-1">
                {isMcp && asset.visibility === 'shared' && asset.enabled && onClone && (
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    disabled={togglingId === asset.id}
                    onClick={() => onClone(asset)}
                    className="h-7 px-2 text-[11px] cursor-pointer"
                  >
                    克隆
                  </Button>
                )}
                {!isMcp && onBrowseFiles && (
                  <button
                    type="button"
                    onClick={() => onBrowseFiles(asset)}
                    className="rounded-lg p-1.5 text-slate-400 hover:bg-slate-100 hover:text-slate-700 dark:hover:bg-slate-800 dark:hover:text-slate-200 cursor-pointer"
                    title="宽屏浏览文件"
                    aria-label={`浏览 ${asset.name} 文件`}
                  >
                    <FolderOpen className="h-3.5 w-3.5" />
                  </button>
                )}
                <button
                  type="button"
                  onClick={() => onEdit(asset, 1)}
                  className="rounded-lg p-1.5 text-slate-400 hover:bg-slate-100 hover:text-slate-700 dark:hover:bg-slate-800 dark:hover:text-slate-200 cursor-pointer"
                  title={isMcp ? '编辑连接设置' : '管理技能详情'}
                  aria-label={isMcp ? `编辑 ${asset.name}` : `查看 ${asset.name}`}
                >
                  <Edit3 className="h-3.5 w-3.5" />
                </button>
                {canDelete && (
                  <button
                    type="button"
                    disabled={togglingId === asset.id}
                    onClick={() => onDelete(asset)}
                    className="rounded-lg p-1.5 text-slate-400 hover:bg-rose-50 hover:text-rose-600 disabled:opacity-40 dark:hover:bg-rose-950/40 cursor-pointer"
                    title="删除"
                    aria-label={`删除 ${asset.name}`}
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                  </button>
                )}
              </div>
            </div>
          </article>
        )
      })}

      {/* Trailing Dashed Add Card */}
      <button
        type="button"
        onClick={onAdd}
        className="flex min-h-[156px] flex-col items-center justify-center gap-2 rounded-xl border-2 border-dashed border-slate-200 bg-slate-50/30 p-4 text-center text-xs text-slate-500 transition-colors hover:border-blue-400 hover:bg-blue-50/30 hover:text-blue-600 dark:border-slate-700 dark:bg-slate-950/20 dark:text-slate-400 dark:hover:border-blue-500/70 dark:hover:bg-blue-950/20 dark:hover:text-blue-300 cursor-pointer"
      >
        <Plus className="h-5 w-5" />
        <span className="font-medium">{isMcp ? '添加 MCP 服务' : '添加技能包'}</span>
      </button>
    </div>
  )
}
