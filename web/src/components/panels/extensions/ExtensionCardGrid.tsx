import React from 'react'
import {
  AlertCircle,
  ChevronRight,
  Edit3,
  FolderOpen,
  Package,
  Plug,
  Plus,
  Trash2,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Switch } from '@/components/ui/switch'
import { type ExtAsset, extAuthLabel, extTransportLabel } from './types'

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
}) => {
  const isMcp = kind === 'mcp'

  if (items.length === 0) {
    return (
      <div className="flex flex-col items-center justify-center px-4 py-12 text-center">
        <p className="text-xs font-medium text-slate-600 dark:text-slate-300">
          {isMcp ? '暂无匹配的 MCP 服务' : '暂无匹配的技能包'}
        </p>
        <p className="mt-1 text-[11px] text-slate-400">
          {isMcp
            ? '添加一个外部 MCP 服务后，可在各智能体的扩展配置中按需挂载。'
            : '上传或创建 SKILL.md 技能包后，可在各智能体中按需启用。'}
        </p>
        <Button
          type="button"
          size="sm"
          onClick={onAdd}
          className="mt-4 h-8 gap-1.5 bg-blue-600 text-xs text-white hover:bg-blue-500 cursor-pointer"
        >
          <Plus className="h-3.5 w-3.5" />
          <span>{isMcp ? '添加 MCP 服务' : '添加技能包'}</span>
        </Button>
      </div>
    )
  }

  return (
    <div className="divide-y divide-slate-100 dark:divide-slate-800">
      {items.map((asset) => {
        const desc = isMcp
          ? String(asset.config?.usage_instructions || asset.config?.description || '').replace(/\s+/g, ' ').trim()
          : String(asset.config?.description || '').replace(/\s+/g, ' ').trim()
        const hasSynced = Boolean(asset.catalog?.synced_at)
        const toolCount = hasSynced && typeof asset.catalog?.tool_count === 'number' ? asset.catalog.tool_count : null
        const stale = hasSynced && Boolean(asset.catalog?.stale)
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
          <div
            key={asset.id}
            className="flex flex-wrap items-center justify-between gap-3 px-4 py-3 transition-colors hover:bg-slate-50/60 dark:hover:bg-slate-800/30"
          >
            {/* Left: Switch + Icon + Info */}
            <div className="flex min-w-0 flex-1 items-start gap-3">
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

              <div
                className={`mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-lg ${
                  isMcp
                    ? 'bg-slate-100 text-slate-600 dark:bg-slate-800 dark:text-slate-300'
                    : 'bg-blue-50 text-blue-600 dark:bg-blue-950/60 dark:text-blue-300'
                }`}
              >
                {isMcp ? <Plug className="h-4 w-4" /> : <Package className="h-4 w-4" />}
              </div>

              <div className="min-w-0 flex-1 space-y-1">
                <div className="flex flex-wrap items-center gap-1.5">
                  <button
                    type="button"
                    onClick={() => onEdit(asset, 1)}
                    className={`truncate text-left text-xs font-semibold hover:text-blue-600 dark:hover:text-blue-400 cursor-pointer ${
                      enabled
                        ? 'text-slate-900 dark:text-slate-100'
                        : 'text-slate-400 dark:text-slate-500'
                    }`}
                    title={asset.name}
                  >
                    {asset.name}
                  </button>
                  <span className="rounded bg-slate-100 px-1.5 py-0.2 text-[10px] text-slate-600 dark:bg-slate-800 dark:text-slate-300">
                    {asset.visibility === 'shared' ? '共享模板' : '个人'}
                  </span>
                  {isMcp ? (
                    <>
                      <span className="rounded bg-slate-100 px-1.5 py-0.2 text-[10px] font-mono text-slate-600 dark:bg-slate-800 dark:text-slate-300">
                        {extTransportLabel(asset)}
                      </span>
                      <span className="rounded bg-slate-100 px-1.5 py-0.2 text-[10px] text-slate-600 dark:bg-slate-800 dark:text-slate-300">
                        {extAuthLabel(asset)}
                      </span>
                      {isOAuth && asset.owned && (
                        <button
                          type="button"
                          onClick={() => onEdit(asset, 1)}
                          className={`rounded px-1.5 py-0.2 text-[10px] font-medium cursor-pointer ${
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
                    <span className={`rounded px-1.5 py-0.2 text-[10px] font-medium ${skillStatusClass}`}>
                      {skillStatusLabel}
                    </span>
                  )}
                </div>

                {desc ? (
                  <p className="line-clamp-1 text-[11px] text-slate-500 dark:text-slate-400" title={desc}>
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

            {/* Right: Meta pill + actions */}
            <div className="flex shrink-0 items-center gap-1.5">
              {isMcp ? (
                <>
                  {!hasUsageInstructions && Boolean(desc) && (
                    <button
                      type="button"
                      onClick={() => onEdit(asset, 2)}
                      title="补充给智能体的使用说明"
                      className="inline-flex items-center rounded-md bg-amber-50 px-2 py-1 text-[10px] font-medium text-amber-700 hover:bg-amber-100 dark:bg-amber-950/50 dark:text-amber-300 cursor-pointer"
                    >
                      未填使用说明
                    </button>
                  )}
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

              {isMcp && asset.visibility === 'shared' && asset.enabled && onClone && (
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  disabled={togglingId === asset.id}
                  onClick={() => onClone(asset)}
                  className="h-7 px-2 text-[11px] cursor-pointer"
                >
                  创建个人连接
                </Button>
              )}
              <button
                type="button"
                onClick={() => onEdit(asset, 1)}
                className="rounded-lg p-1.5 text-slate-400 hover:bg-slate-100 hover:text-slate-700 dark:hover:bg-slate-800 dark:hover:text-slate-200 cursor-pointer"
                title={isMcp ? '编辑连接设置' : '查看版本与文件'}
                aria-label={isMcp ? `编辑 ${asset.name}` : `查看 ${asset.name}`}
              >
                {isMcp ? <Edit3 className="h-3.5 w-3.5" /> : <FolderOpen className="h-3.5 w-3.5" />}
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
        )
      })}
    </div>
  )
}
