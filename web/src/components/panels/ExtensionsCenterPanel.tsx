import React, { useCallback, useEffect, useMemo, useState } from 'react'
import {
  AlertTriangle,
  Compass,
  Loader2,
  Package,
  Plug,
  Plus,
  RefreshCw,
  Search,
  ShieldCheck,
  SlidersHorizontal,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { ConfirmationDialog } from '@/components/common/ConfirmationDialog'
import { useApiStore } from '@/stores/apiStore'
import { ExtensionManagerDialog } from './agent/ExtensionManagerDialog'
import { ExtensionMarketPanel } from './agent/ExtensionMarketPanel'
import { ExtensionCardGrid } from './extensions/ExtensionCardGrid'
import { ExtensionDrawer } from './extensions/ExtensionDrawer'
import { SkillFilesDrawer } from './extensions/SkillFilesDrawer'
import { TenantMcpGovernancePanel } from './extensions/TenantMcpGovernancePanel'
import { FilterSegmentedBar, SettingsPageShell } from './settings/SettingsPageShell'
import { SETTINGS_SECTION_META } from './settings/settingsNavMeta'
import {
  type ExtAsset,
  type ExtFilter,
  extRequest,
} from './extensions/types'

type CenterTab = 'mcp' | 'skill_package' | 'market' | 'governance'

interface ExtensionsCenterPanelProps {
  initialTab?: 'mcp' | 'skill_package'
  focusAssetId?: string
  onClearFocusAsset?: () => void
  onDirtyChange?: (dirty: boolean) => void
}

export const ExtensionsCenterPanel: React.FC<ExtensionsCenterPanelProps> = ({
  initialTab = 'mcp',
  focusAssetId,
  onClearFocusAsset,
  onDirtyChange,
}) => {
  const showToast = useApiStore((state) => state.showToast)
  const [centerTab, setCenterTab] = useState<CenterTab>(initialTab)
  const [marketProvider, setMarketProvider] = useState<'mcp' | 'skill-packages'>(
    initialTab === 'skill_package' ? 'skill-packages' : 'mcp',
  )
  const [filesDrawerAsset, setFilesDrawerAsset] = useState<ExtAsset | null>(null)
  const [assets, setAssets] = useState<ExtAsset[]>([])
  const [canManageTemplates, setCanManageTemplates] = useState(false)
  const [secretsAvailable, setSecretsAvailable] = useState(true)
  const [mcpAccess, setMcpAccess] = useState<{ allowed: boolean; reason: string } | null>(null)
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState('')
  const [query, setQuery] = useState('')
  const [filter, setFilter] = useState<ExtFilter>('all')
  const [togglingId, setTogglingId] = useState('')
  const [deleteTarget, setDeleteTarget] = useState<ExtAsset | null>(null)
  const [uninstallTarget, setUninstallTarget] = useState<ExtAsset | null>(null)
  const [drawer, setDrawer] = useState<{
    open: boolean
    mode: 'add-mcp' | 'edit-mcp' | 'add-skill' | 'edit-skill'
    asset: ExtAsset | null
    step: 1 | 2
  }>({ open: false, mode: 'add-mcp', asset: null, step: 1 })
  const [legacyModal, setLegacyModal] = useState<{
    tab?: 'mcp' | 'skill_package'
    connectionId?: string
    packageId?: string
  } | null>(null)

  useEffect(() => {
    setCenterTab(initialTab)
  }, [initialTab])

  const loadData = useCallback(async (): Promise<ExtAsset[]> => {
    setLoading(true)
    setLoadError('')
    try {
      const catData = await extRequest<{
        assets: ExtAsset[]
        can_manage_templates?: boolean
        secrets_available?: boolean
        mcp_access?: { allowed: boolean; reason: string }
      }>('', { cache: 'no-store' })
      const nextAssets = Array.isArray(catData?.assets) ? catData.assets : []
      setAssets(nextAssets)
      setCanManageTemplates(Boolean(catData?.can_manage_templates))
      setSecretsAvailable(catData?.secrets_available !== false)
      setMcpAccess(catData?.mcp_access || null)
      return nextAssets
    } catch (err: any) {
      setLoadError(String(err?.message || err))
      return []
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void loadData()
  }, [loadData])

  // Deep-link from Agent drawer: switch to the exact tab & open the targeted asset drawer.
  useEffect(() => {
    if (!focusAssetId || !assets.length) return
    const target = assets.find((item) => item.id === focusAssetId)
    if (target && (target.kind === 'mcp' || target.kind === 'skill_package')) {
      setCenterTab(target.kind)
      setDrawer({
        open: true,
        mode: target.kind === 'mcp' ? 'edit-mcp' : 'edit-skill',
        asset: target,
        step: 1,
      })
    }
    onClearFocusAsset?.()
  }, [focusAssetId, assets, onClearFocusAsset])

  const filteredAssets = useMemo(() => {
    const kind = centerTab === 'skill_package' ? 'skill_package' : 'mcp'
    const q = query.trim().toLowerCase()
    return assets.filter((item) => {
      if (item.kind !== kind) return false
      if (filter === 'enabled' && !(item.kind === 'skill_package' ? Boolean(item.install?.enabled) : item.enabled)) return false
      if (filter === 'personal' && item.visibility !== 'personal') return false
      if (filter === 'shared' && item.visibility !== 'shared') return false
      if (!q) return true
      return `${item.name} ${item.config?.description || ''} ${item.config?.usage_instructions || ''}`
        .toLowerCase()
        .includes(q)
    })
  }, [assets, centerTab, query, filter])

  const mcpCount = useMemo(() => assets.filter((a) => a.kind === 'mcp').length, [assets])
  const skillCount = useMemo(() => assets.filter((a) => a.kind === 'skill_package').length, [assets])

  const handleToggleEnabled = async (asset: ExtAsset) => {
    if (togglingId) return
    if (asset.kind === 'mcp' && !asset.owned) return
    if (asset.kind === 'skill_package' && asset.install?.enabled) {
      // Uninstalling a skill removes personal bindings from all bots; confirm explicitly first.
      setUninstallTarget(asset)
      return
    }
    if (asset.kind === 'skill_package' && !asset.enabled) return
    setTogglingId(asset.id)
    try {
      if (asset.kind === 'mcp') {
        await extRequest(`/mcp/${asset.id}/metadata`, {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            enabled: !asset.enabled,
            expected_version: asset.version,
          }),
        })
        showToast({ type: 'success', message: asset.enabled ? `已停用「${asset.name}」` : `已启用「${asset.name}」` })
      } else if (asset.kind === 'skill_package') {
        const data = await extRequest<{ versions: Array<{ id: string }> }>(
          `/skill-packages/${asset.id}/versions`,
          { cache: 'no-store' },
        )
        const versions = Array.isArray(data?.versions) ? data.versions : []
        const candidate = versions[0]
        if (!candidate?.id) {
          throw new Error('该技能包暂无可安装的版本')
        }
        await extRequest(`/skill-packages/${asset.id}/install`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            version_id: candidate.id,
            expected_generation: asset.install?.generation || 0,
          }),
        })
        showToast({ type: 'success', message: `已安装并启用技能包「${asset.name}」` })
      }
      await loadData()
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setTogglingId('')
    }
  }

  const handleConfirmUninstall = async () => {
    if (!uninstallTarget?.install) return
    const target = uninstallTarget
    setUninstallTarget(null)
    setTogglingId(target.id)
    try {
      await extRequest(
        `/skill-packages/${target.id}/install?expected_generation=${target.install!.generation}`,
        { method: 'DELETE' },
      )
      showToast({ type: 'success', message: `已卸载技能包「${target.name}」` })
      await loadData()
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setTogglingId('')
    }
  }

  const handleCloneMcp = async (asset: ExtAsset) => {
    if (togglingId) return
    setTogglingId(asset.id)
    try {
      const copyName = `${asset.name}（我的连接）`.slice(0, 128)
      const cloned = await extRequest<ExtAsset>(`/mcp/${asset.id}/clone`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name: copyName }),
      })
      showToast({ type: 'success', message: `已创建个人连接「${cloned.name}」` })
      await loadData()
      setDrawer({ open: true, mode: 'edit-mcp', asset: cloned, step: 1 })
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setTogglingId('')
    }
  }

  const handleConfirmDelete = async () => {
    if (!deleteTarget) return
    const target = deleteTarget
    setDeleteTarget(null)
    setTogglingId(target.id)
    try {
      await extRequest(`/${target.id}?expected_version=${target.version}`, { method: 'DELETE' })
      showToast({ type: 'success', message: `已删除「${target.name}」` })
      await loadData()
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setTogglingId('')
    }
  }

  const handleDrawerChanged = async (focusId?: string, nextStep?: 1 | 2) => {
    const latestAssets = await loadData()
    if (focusId) {
      const hit = latestAssets.find((a) => a.id === focusId)
      if (hit) {
        setDrawer((prev) => ({
          ...prev,
          asset: hit,
          mode: hit.kind === 'mcp' ? 'edit-mcp' : 'edit-skill',
          ...(nextStep ? { step: nextStep } : {}),
        }))
      }
    }
  }

  return (
    <SettingsPageShell
      title={SETTINGS_SECTION_META.extensions.label}
      description={SETTINGS_SECTION_META.extensions.description}
      actions={
        <>
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => setLegacyModal({ tab: centerTab === 'skill_package' ? 'skill_package' : 'mcp' })}
            className="h-8 text-xs cursor-pointer"
          >
            <SlidersHorizontal className="mr-1 h-3.5 w-3.5" />
            高级治理
          </Button>
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => void loadData()}
            className="h-8 text-xs cursor-pointer"
          >
            <RefreshCw className={`mr-1 h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
            刷新
          </Button>
          <Button
            type="button"
            size="sm"
            onClick={() =>
              setDrawer({
                open: true,
                mode: centerTab === 'skill_package' ? 'add-skill' : 'add-mcp',
                asset: null,
                step: 1,
              })
            }
            className="h-8 bg-blue-600 text-xs text-white hover:bg-blue-500 cursor-pointer"
          >
            <Plus className="mr-1 h-3.5 w-3.5" />
            {centerTab === 'skill_package' ? '添加技能包' : '添加 MCP'}
          </Button>
        </>
      }
      tabs={[
        { id: 'mcp', label: '接入 MCP 工具', count: mcpCount, Icon: Plug },
        { id: 'skill_package', label: '技能包', count: skillCount, Icon: Package },
        { id: 'market', label: '扩展市场', Icon: Compass },
        ...(canManageTemplates ? [{ id: 'governance', label: '租户治理', Icon: ShieldCheck }] : []),
      ]}
      activeTab={centerTab}
      onTabChange={(id) => {
        const next = id as CenterTab
        if (next === 'market' && centerTab === 'skill_package') {
          setMarketProvider('skill-packages')
        } else if (next === 'market' && centerTab === 'mcp') {
          setMarketProvider('mcp')
        }
        setCenterTab(next)
      }}
    >
      <div className="space-y-4">
        {loadError && (
          <div className="rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-xs text-rose-700 dark:border-rose-900 dark:bg-rose-950/40 dark:text-rose-300">
            加载扩展数据失败：{loadError}
          </div>
        )}
        {!secretsAvailable && (
          <div className="flex items-start gap-2 rounded-xl border border-amber-200 bg-amber-50/80 px-4 py-2.5 text-xs text-amber-800 dark:border-amber-900 dark:bg-amber-950/40 dark:text-amber-200">
            <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
            <span>
              服务端尚未配置扩展主密钥（<code className="font-mono">NOVA_STUDIO_EXTENSION_MASTER_KEY</code> 或{' '}
              <code className="font-mono">NOVA_STUDIO_CREDENTIAL_MASTER_KEY</code>），暂时无法保存 MCP 个人凭据与 OAuth 令牌。
            </span>
          </div>
        )}
        {mcpAccess && !mcpAccess.allowed && centerTab === 'mcp' && (
          <div className="flex items-start gap-2 rounded-xl border border-amber-200 bg-amber-50/80 px-4 py-2.5 text-xs text-amber-800 dark:border-amber-900 dark:bg-amber-950/40 dark:text-amber-200">
            <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
            <span>{mcpAccess.reason || '当前账户暂无外部 MCP 调用权限。'}</span>
          </div>
        )}

        {centerTab === 'governance' ? (
          <TenantMcpGovernancePanel />
        ) : (
        <div className="overflow-hidden rounded-xl border border-slate-200/90 bg-white shadow-2xs dark:border-slate-800 dark:bg-slate-900">
          {centerTab === 'market' ? (
            <div className="space-y-4 p-4">
              <FilterSegmentedBar
                ariaLabel="选择市场分类"
                value={marketProvider}
                onChange={(val) => setMarketProvider(val as 'mcp' | 'skill-packages')}
                options={[
                  { value: 'mcp', label: 'MCP 服务市场' },
                  { value: 'skill-packages', label: 'skills.sh 技能包' },
                ]}
              />
              <ExtensionMarketPanel
                provider={marketProvider}
                onChanged={async () => {
                  await loadData()
                }}
                onManage={async (assetId) => {
                  const latest = await loadData()
                  const hit = latest.find((a) => a.id === assetId)
                  if (hit && (hit.kind === 'mcp' || hit.kind === 'skill_package')) {
                    setCenterTab(hit.kind)
                    setDrawer({
                      open: true,
                      mode: hit.kind === 'mcp' ? 'edit-mcp' : 'edit-skill',
                      asset: hit,
                      step: 1,
                    })
                  } else {
                    setLegacyModal({ tab: marketProvider === 'mcp' ? 'mcp' : 'skill_package', connectionId: assetId })
                  }
                }}
                onPrepareStdio={(name, pkg) => {
                  setLegacyModal({ tab: 'mcp' })
                  showToast({ type: 'info', message: `请在高级治理中准备「${name}」的本机运行环境（${pkg?.identifier || ''}）` })
                }}
              />
            </div>
          ) : (
            <>
              {/* Filter + Search toolbar */}
              <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-100 px-4 py-3 dark:border-slate-800">
                <FilterSegmentedBar
                  ariaLabel="筛选扩展状态"
                  value={filter}
                  onChange={setFilter}
                  options={[
                    { value: 'all', label: '全部' },
                    { value: 'enabled', label: '已启用' },
                    { value: 'personal', label: '个人' },
                    { value: 'shared', label: '共享' },
                  ]}
                />

                <div className="relative w-full sm:w-60">
                  <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-slate-400" />
                  <input
                    value={query}
                    onChange={(e) => setQuery(e.target.value)}
                    placeholder="搜索名称或说明…"
                    className="h-8 w-full rounded-lg border border-slate-200 bg-slate-50/70 pl-8 pr-3 text-xs text-slate-800 placeholder:text-slate-400 focus-visible:border-blue-500 focus-visible:bg-white focus-visible:outline-none dark:border-slate-700 dark:bg-slate-950/60 dark:text-slate-100 dark:focus-visible:bg-slate-950"
                  />
                </div>
              </div>

              {loading && assets.length === 0 ? (
                <div className="flex items-center justify-center gap-2 py-16 text-xs text-slate-500">
                  <Loader2 className="h-4 w-4 animate-spin text-blue-500" />
                  正在加载{centerTab === 'mcp' ? ' MCP 服务' : '技能包'}…
                </div>
              ) : (
                <ExtensionCardGrid
                  kind={centerTab}
                  items={filteredAssets}
                  togglingId={togglingId}
                  canManageTemplates={canManageTemplates}
                  onAdd={() =>
                    setDrawer({
                      open: true,
                      mode: centerTab === 'mcp' ? 'add-mcp' : 'add-skill',
                      asset: null,
                      step: 1,
                    })
                  }
                  onEdit={(asset, step = 1) =>
                    setDrawer({
                      open: true,
                      mode: asset.kind === 'mcp' ? 'edit-mcp' : 'edit-skill',
                      asset,
                      step,
                    })
                  }
                  onClone={(asset) => void handleCloneMcp(asset)}
                  onDelete={(asset) => setDeleteTarget(asset)}
                  onToggleEnabled={(asset) => void handleToggleEnabled(asset)}
                  onBrowseFiles={centerTab === 'skill_package' ? (asset) => setFilesDrawerAsset(asset) : undefined}
                />
              )}
            </>
          )}
        </div>
        )}
      </div>

      <ExtensionDrawer
        open={drawer.open}
        mode={drawer.mode}
        asset={drawer.asset}
        initialStep={drawer.step}
        canManageTemplates={canManageTemplates}
        secretsAvailable={secretsAvailable}
        onClose={() => {
          setDrawer((prev) => ({ ...prev, open: false }))
          onDirtyChange?.(false)
        }}
        onDirtyChange={onDirtyChange}
        onChanged={handleDrawerChanged}
        onOpenLegacyAdvanced={(opts) => {
          setDrawer((prev) => ({ ...prev, open: false }))
          onDirtyChange?.(false)
          setLegacyModal(opts)
        }}
        showToast={showToast}
      />

      <SkillFilesDrawer
        open={Boolean(filesDrawerAsset)}
        asset={filesDrawerAsset}
        onClose={() => setFilesDrawerAsset(null)}
      />

      {legacyModal && (
        <ExtensionManagerDialog
          initialTab={legacyModal.tab}
          initialConnection={legacyModal.connectionId}
          initialPackage={legacyModal.packageId}
          onClose={() => {
            setLegacyModal(null)
            void loadData()
          }}
        />
      )}

      {uninstallTarget && (
        <ConfirmationDialog
          title={`卸载技能包「${uninstallTarget.name}」？`}
          description="卸载将停止此技能包的个人安装，并级联移除所有智能体中的个人关联。技能包和历史版本仍会保留，可随时重新安装。"
          confirmLabel="确认卸载"
          destructive
          onCancel={() => setUninstallTarget(null)}
          onConfirm={() => void handleConfirmUninstall()}
        />
      )}

      {deleteTarget && (
        <ConfirmationDialog
          title={`删除「${deleteTarget.name}」？`}
          description="删除后将移除此扩展及其关联与本地凭据，无法撤销。"
          confirmLabel="确认删除"
          destructive
          onCancel={() => setDeleteTarget(null)}
          onConfirm={() => void handleConfirmDelete()}
        />
      )}
    </SettingsPageShell>
  )
}
