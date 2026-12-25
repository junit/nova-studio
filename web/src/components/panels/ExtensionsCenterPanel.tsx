import React, { useCallback, useEffect, useMemo, useState } from 'react'
import {
  Loader2,
  Package,
  Plug,
  Plus,
  RefreshCw,
  Search,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { ConfirmationDialog } from '@/components/common/ConfirmationDialog'
import { useApiStore } from '@/stores/apiStore'
import { ExtensionManagerDialog } from './agent/ExtensionManagerDialog'
import { ExtensionCardGrid } from './extensions/ExtensionCardGrid'
import { ExtensionDrawer } from './extensions/ExtensionDrawer'
import { FilterSegmentedBar, SettingsPageShell } from './settings/SettingsPageShell'
import { SETTINGS_SECTION_META } from './settings/settingsNavMeta'
import {
  type ExtAsset,
  type ExtFilter,
  extRequest,
} from './extensions/types'

type CenterTab = 'mcp' | 'skill_package'

export const ExtensionsCenterPanel: React.FC<{ initialTab?: 'mcp' | 'skill_package' }> = ({
  initialTab = 'mcp',
}) => {
  const showToast = useApiStore((state) => state.showToast)
  const [centerTab, setCenterTab] = useState<CenterTab>(initialTab)
  const [assets, setAssets] = useState<ExtAsset[]>([])
  const [canManageTemplates, setCanManageTemplates] = useState(false)
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState('')
  const [query, setQuery] = useState('')
  const [filter, setFilter] = useState<ExtFilter>('all')
  const [togglingId, setTogglingId] = useState('')
  const [deleteTarget, setDeleteTarget] = useState<ExtAsset | null>(null)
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

  const loadData = useCallback(async () => {
    setLoading(true)
    setLoadError('')
    try {
      const catData = await extRequest<{ assets: ExtAsset[]; can_manage_templates?: boolean }>('', { cache: 'no-store' })
      setAssets(Array.isArray(catData?.assets) ? catData.assets : [])
      setCanManageTemplates(Boolean(catData?.can_manage_templates))
    } catch (err: any) {
      setLoadError(String(err?.message || err))
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void loadData()
  }, [loadData])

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
    if (!asset.owned || togglingId) return
    setTogglingId(asset.id)
    try {
      if (asset.kind === 'mcp') {
        await extRequest(`/mcp/${asset.id}`, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            name: asset.name,
            config: asset.config,
            enabled: !asset.enabled,
            expected_version: asset.version,
          }),
        })
        showToast({ type: 'success', message: asset.enabled ? `已停用「${asset.name}」` : `已启用「${asset.name}」` })
      } else if (asset.kind === 'skill_package') {
        if (asset.install?.enabled) {
          await extRequest(`/skill-packages/${asset.id}/install?expected_generation=${asset.install.generation}`, {
            method: 'DELETE',
          })
          showToast({ type: 'success', message: `已停用技能包「${asset.name}」` })
        } else {
          const data = await extRequest<{ versions: Array<{ id: string; archived_at?: string | null; archived?: boolean }> }>(
            `/skill-packages/${asset.id}/versions`,
          )
          const versions = Array.isArray(data?.versions) ? data.versions : []
          const candidate = versions.find((v) => !v.archived && !v.archived_at) || versions[0]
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
      }
      await loadData()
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
    await loadData()
    if (focusId) {
      const latest = await extRequest<{ assets: ExtAsset[] }>('', { cache: 'no-store' }).catch(() => null)
      const hit = latest?.assets?.find((a) => a.id === focusId)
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
        { id: 'mcp', label: '外部 MCP', count: mcpCount, Icon: Plug },
        { id: 'skill_package', label: '技能包', count: skillCount, Icon: Package },
      ]}
      activeTab={centerTab}
      onTabChange={(id) => setCenterTab(id as CenterTab)}
    >
      <div className="space-y-4">
        {loadError && (
          <div className="rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-xs text-rose-700 dark:border-rose-900 dark:bg-rose-950/40 dark:text-rose-300">
            加载扩展数据失败：{loadError}
          </div>
        )}

        <div className="overflow-hidden rounded-xl border border-slate-200/90 bg-white shadow-2xs dark:border-slate-800 dark:bg-slate-900">
          {/* Filter + Search toolbar (aligned 1:1 with ModelLibraryTab) */}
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

          {(centerTab === 'mcp' || centerTab === 'skill_package') &&
            (loading && assets.length === 0 ? (
              <div className="flex items-center justify-center gap-2 py-16 text-xs text-slate-500">
                <Loader2 className="h-4 w-4 animate-spin text-blue-500" />
                正在加载{centerTab === 'mcp' ? ' MCP 服务' : '技能包'}…
              </div>
            ) : (
              <ExtensionCardGrid
                kind={centerTab}
                items={filteredAssets}
                togglingId={togglingId}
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
                onDelete={(asset) => setDeleteTarget(asset)}
                onToggleEnabled={(asset) => void handleToggleEnabled(asset)}
              />
            ))}
        </div>
      </div>

      <ExtensionDrawer
        open={drawer.open}
        mode={drawer.mode}
        asset={drawer.asset}
        initialStep={drawer.step}
        canManageTemplates={canManageTemplates}
        onClose={() => setDrawer((prev) => ({ ...prev, open: false }))}
        onChanged={handleDrawerChanged}
        onOpenLegacyAdvanced={(opts) => {
          setDrawer((prev) => ({ ...prev, open: false }))
          setLegacyModal(opts)
        }}
        showToast={showToast}
      />

      {legacyModal && (
        <ExtensionManagerDialog
          botId="default_assistant"
          initialTab={legacyModal.tab}
          initialConnection={legacyModal.connectionId}
          initialPackage={legacyModal.packageId}
          onClose={() => {
            setLegacyModal(null)
            void loadData()
          }}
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
