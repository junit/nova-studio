import React, { useCallback, useEffect, useRef, useState } from 'react'
import {
  Layers,
  Loader2,
  Plus,
  RefreshCw,
  Save,
  Server,
  ShieldAlert,
  SlidersHorizontal,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { ConfirmationDialog } from '@/components/common/ConfirmationDialog'
import {
  deleteModelChannel,
  deleteRegisteredModel,
  fetchModelRegistry,
  modelLabel,
  testRegisteredModel,
  updateRegisteredModel,
  type ModelChannelItem,
  type ModelRegistrySnapshot,
  type ModelUsageInfo,
  type RegisteredModelItem,
} from '@/lib/model-registry'
import { SettingsPageShell, SettingsStickyFooter } from '../SettingsPageShell'
import { SETTINGS_SECTION_META } from '../settingsNavMeta'
import { ModelLibraryTab } from './ModelLibraryTab'
import { ModelChannelsTab } from './ModelChannelsTab'
import {
  ModelDefaultsTab,
  type ModelDefaultsFooterState,
  type ModelDefaultsTabHandle,
} from './ModelDefaultsTab'
import { ChannelEditorDialog } from './ChannelEditorDialog'
import { ModelEditorDialog } from './ModelEditorDialog'
import { ModelUsageConflictDialog } from './ModelUsageConflictDialog'

type SubTab = 'library' | 'channels' | 'defaults'

interface Props {
  onNavigateSection?: (next: 'model' | 'network' | 'security') => void
  onDirtyChange?: (dirty: boolean) => void
}

export const ModelManagementPanel: React.FC<Props> = ({
  onNavigateSection,
  onDirtyChange,
}) => {
  const [subTab, setSubTab] = useState<SubTab>('library')
  const [registry, setRegistry] = useState<ModelRegistrySnapshot | null>(null)
  const [loading, setLoading] = useState(true)
  const [forbidden, setForbidden] = useState(false)
  const [error, setError] = useState('')
  const [toast, setToast] = useState<{ ok: boolean; text: string } | null>(null)

  const [testingModelId, setTestingModelId] = useState<string | null>(null)
  const [testResults, setTestResults] = useState<Record<string, { ok: boolean; text: string }>>({})

  // Dialogs
  const [channelDialogOpen, setChannelDialogOpen] = useState(false)
  const [editingChannel, setEditingChannel] = useState<ModelChannelItem | null>(null)
  const [initialChannelPreset, setInitialChannelPreset] = useState<string | undefined>(undefined)

  const [modelDialogOpen, setModelDialogOpen] = useState(false)
  const [editingModel, setEditingModel] = useState<RegisteredModelItem | null>(null)
  const [modelInitialChannelId, setModelInitialChannelId] = useState<string | undefined>(undefined)
  const [modelInitialMode, setModelInitialMode] = useState<'batch' | 'manual'>('batch')

  const [pendingDeleteModel, setPendingDeleteModel] = useState<RegisteredModelItem | null>(null)
  const [pendingDeleteChannel, setPendingDeleteChannel] = useState<ModelChannelItem | null>(null)
  const [conflictInfo, setConflictInfo] = useState<{ label: string; usage: ModelUsageInfo } | null>(null)
  const defaultsRef = useRef<ModelDefaultsTabHandle>(null)
  const [defaultsState, setDefaultsState] = useState<ModelDefaultsFooterState>({
    dirty: false,
    saving: false,
    error: '',
    notice: '',
  })

  const flash = useCallback((ok: boolean, text: string) => {
    setToast({ ok, text })
    window.setTimeout(() => {
      setToast((prev) => (prev?.text === text ? null : prev))
    }, 4000)
  }, [])

  const loadRegistry = useCallback(async () => {
    setLoading(true)
    setError('')
    setForbidden(false)
    try {
      const snap = await fetchModelRegistry()
      setRegistry(snap)
    } catch (e: any) {
      if (e?.status === 403) {
        setForbidden(true)
      } else {
        setError(e?.message || '未能加载模型库')
      }
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void loadRegistry()
  }, [loadRegistry])

  useEffect(() => {
    if (subTab !== 'defaults') {
      onDirtyChange?.(false)
    }
  }, [subTab, onDirtyChange])

  if (loading) {
    return (
      <div className="flex items-center gap-2 p-6 text-sm text-slate-500 dark:text-slate-400" role="status">
        <Loader2 className="h-4 w-4 animate-spin" />
        <span>正在加载模型库…</span>
      </div>
    )
  }

  if (forbidden) {
    return (
      <div className="mx-auto max-w-2xl space-y-3 p-8 text-center">
        <ShieldAlert className="mx-auto h-8 w-8 text-amber-500" />
        <h3 className="text-base font-semibold text-slate-900 dark:text-slate-100">仅管理员可管理全局模型库</h3>
        <p className="text-sm text-slate-500 dark:text-slate-400">
          模型渠道、密钥和默认角色仅对管理员开放；普通用户可在会话输入框内自由切换已启用的对话模型。
        </p>
      </div>
    )
  }

  if (!registry) {
    return (
      <div className="space-y-3 p-6">
        <p role="alert" className="text-sm text-rose-600 dark:text-rose-400">
          {error || '未能载入模型库'}
        </p>
        <Button type="button" variant="outline" size="sm" onClick={() => void loadRegistry()}>
          <RefreshCw className="mr-1.5 h-3.5 w-3.5" />
          重新载入
        </Button>
      </div>
    )
  }

  const defaultChat = registry.models.find((m) => m.id === registry.role_defaults.chat_model_id)
  const defaultChatChannel = defaultChat
    ? registry.channels.find((c) => c.id === defaultChat.channel_id)
    : undefined
  const defaultChatIsLocal = Boolean(
    defaultChatChannel &&
      (defaultChatChannel.provider_type === 'ollama' ||
        (() => {
          try {
            const host = new URL(defaultChatChannel.base_url || '').hostname.toLowerCase()
            return host === 'localhost' || host === '127.0.0.1' || host === '::1' || host === '[::1]'
          } catch {
            return false
          }
        })()),
  )
  const defaultChatNeedsSetup =
    !defaultChat || !defaultChat.enabled || (!defaultChatChannel?.has_api_key && !defaultChatIsLocal)
  const enabledCount = registry.models.filter((m) => m.enabled).length

  const openAddChannel = (presetId?: string) => {
    setEditingChannel(null)
    setInitialChannelPreset(presetId)
    setChannelDialogOpen(true)
  }

  const openAddModel = (channelId?: string, mode: 'batch' | 'manual' = 'batch') => {
    setEditingModel(null)
    setModelInitialChannelId(channelId)
    setModelInitialMode(mode)
    setModelDialogOpen(true)
  }

  const handleToggleEnabled = async (model: RegisteredModelItem, enabled: boolean) => {
    try {
      const res = await updateRegisteredModel(model.id, {
        channel_id: model.channel_id,
        model_name: model.model_name,
        display_name: model.display_name,
        kind: model.kind,
        enabled,
        context_window: model.context_window,
        supports_vision: model.supports_vision,
        supports_reasoning: model.supports_reasoning,
        api_protocol: model.api_protocol,
        description: model.description,
      })
      setRegistry(res.registry)
      flash(true, `${modelLabel(model)} 已${enabled ? '启用' : '停用'}`)
    } catch (e: any) {
      flash(false, e?.message || '更新状态失败')
    }
  }

  const handleTestModel = async (model: RegisteredModelItem) => {
    setTestingModelId(model.id)
    try {
      const res = await testRegisteredModel(model.id)
      setTestResults((prev) => ({
        ...prev,
        [model.id]: {
          ok: Boolean(res.success),
          text: res.success ? res.message || '连通成功' : res.error || '连通失败',
        },
      }))
    } catch (e: any) {
      setTestResults((prev) => ({
        ...prev,
        [model.id]: { ok: false, text: e?.message || '测试请求失败' },
      }))
    } finally {
      setTestingModelId(null)
    }
  }

  const confirmDeleteModel = async () => {
    if (!pendingDeleteModel) return
    const target = pendingDeleteModel
    setPendingDeleteModel(null)
    try {
      const res = await deleteRegisteredModel(target.id)
      setRegistry(res.registry)
      flash(true, `已删除模型「${modelLabel(target)}」`)
    } catch (e: any) {
      if (e?.status === 409 && e?.usage) {
        setConflictInfo({ label: modelLabel(target), usage: e.usage })
      } else {
        flash(false, e?.message || '删除模型失败')
      }
    }
  }

  const confirmDeleteChannel = async () => {
    if (!pendingDeleteChannel) return
    const target = pendingDeleteChannel
    setPendingDeleteChannel(null)
    try {
      const res = await deleteModelChannel(target.id)
      setRegistry(res.registry)
      flash(true, `已删除渠道「${target.name}」`)
    } catch (e: any) {
      flash(false, e?.message || '删除渠道失败')
    }
  }

  return (
    <SettingsPageShell
      title={SETTINGS_SECTION_META.model.label}
      description={SETTINGS_SECTION_META.model.description}
      meta={
        <div className="flex flex-wrap items-center gap-2">
          <span>
            默认对话：
            <strong className="ml-1 font-mono font-medium text-slate-800 dark:text-slate-200">
              {defaultChat ? modelLabel(defaultChat) : '未设置'}
            </strong>
          </span>
          <span className="text-slate-300 dark:text-slate-700">·</span>
          <span>已启用 {enabledCount}/{registry.models.length} 个模型</span>
          <span className="text-slate-300 dark:text-slate-700">·</span>
          <span>{registry.channels.length} 个渠道</span>
        </div>
      }
      actions={
        <>
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => openAddChannel(undefined)}
            className="h-8 gap-1.5 text-xs cursor-pointer"
          >
            <Server className="h-3.5 w-3.5" />
            <span>新增渠道</span>
          </Button>
          <Button
            type="button"
            size="sm"
            onClick={() => openAddModel(undefined, 'batch')}
            className="h-8 gap-1.5 bg-blue-600 text-xs text-white hover:bg-blue-500 cursor-pointer"
          >
            <Plus className="h-3.5 w-3.5" />
            <span>添加模型</span>
          </Button>
        </>
      }
      tabs={[
        { id: 'library', label: '模型列表', count: registry.models.length, Icon: Layers },
        { id: 'channels', label: '接入渠道', count: registry.channels.length, Icon: Server },
        { id: 'defaults', label: '默认配置', Icon: SlidersHorizontal },
      ]}
      activeTab={subTab}
      onTabChange={(id) => setSubTab(id as SubTab)}
      footer={
        subTab === 'defaults' ? (
          <SettingsStickyFooter
            status={
              defaultsState.saving ? (
                <span className="inline-flex items-center gap-2 text-slate-500 dark:text-slate-400">
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                  正在保存默认配置…
                </span>
              ) : defaultsState.error ? (
                <span role="alert" className="text-rose-600 dark:text-rose-400">
                  {defaultsState.error}
                </span>
              ) : defaultsState.notice ? (
                <span role="status" className="text-emerald-700 dark:text-emerald-400">
                  {defaultsState.notice}
                </span>
              ) : defaultsState.dirty ? (
                <span className="text-amber-700 dark:text-amber-400">有未保存的默认配置或运行参数更改</span>
              ) : (
                <span className="text-slate-400 dark:text-slate-500">当前配置已与服务端同步</span>
              )
            }
            actions={
              <>
                {defaultsState.dirty && (
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    disabled={defaultsState.saving}
                    onClick={() => defaultsRef.current?.reset()}
                    className="h-8 text-xs cursor-pointer"
                  >
                    放弃修改
                  </Button>
                )}
                <Button
                  type="button"
                  size="sm"
                  disabled={defaultsState.saving || !defaultsState.dirty}
                  onClick={() => void defaultsRef.current?.save()}
                  className="h-8 gap-1.5 bg-blue-600 text-xs text-white hover:bg-blue-500 cursor-pointer"
                >
                  {defaultsState.saving ? (
                    <Loader2 className="h-3.5 w-3.5 animate-spin" />
                  ) : (
                    <Save className="h-3.5 w-3.5" />
                  )}
                  <span>{defaultsState.saving ? '保存中…' : '保存默认配置'}</span>
                </Button>
              </>
            }
          />
        ) : undefined
      }
    >
      <div className="space-y-4">
        {defaultChatNeedsSetup && (
          <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-200 bg-amber-50/80 px-4 py-2.5 text-xs text-amber-900 dark:border-amber-900/70 dark:bg-amber-950/35 dark:text-amber-200">
            <span>
              {!defaultChat
                ? '尚未指定默认对话模型，添加渠道并导入模型后即可开始聊天。'
                : !defaultChat.enabled
                ? `当前默认对话模型「${defaultChat.display_name || defaultChat.model_name}」已被停用，请重新启用或切换默认模型。`
                : '当前默认对话模型尚未配置 API Key，填入任意渠道密钥（或连接本地模型）后即可开始聊天。'}
            </span>
            <div className="flex items-center gap-2">
              {defaultChatChannel && (
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  className="h-7 border-amber-300 bg-white text-[11px] text-amber-800 hover:bg-amber-100 dark:border-amber-800 dark:bg-slate-900 dark:text-amber-200 cursor-pointer"
                  onClick={() => {
                    setEditingChannel(defaultChatChannel)
                    setChannelDialogOpen(true)
                  }}
                >
                  填写「{defaultChatChannel.name}」密钥
                </Button>
              )}
              <Button
                type="button"
                size="sm"
                className="h-7 bg-blue-600 text-[11px] text-white hover:bg-blue-500 cursor-pointer"
                onClick={() => openAddChannel(undefined)}
              >
                接入新渠道
              </Button>
            </div>
          </div>
        )}
        {toast && (
          <div
            role={toast.ok ? 'status' : 'alert'}
            className={`rounded-xl border px-3.5 py-2 text-xs ${
              toast.ok
                ? 'border-emerald-200 bg-emerald-50 text-emerald-800 dark:border-emerald-900/60 dark:bg-emerald-950/30 dark:text-emerald-300'
                : 'border-rose-200 bg-rose-50 text-rose-800 dark:border-rose-900/60 dark:bg-rose-950/30 dark:text-rose-300'
            }`}
          >
            {toast.text}
          </div>
        )}

        {subTab === 'library' && (
          <ModelLibraryTab
            models={registry.models}
            testingModelId={testingModelId}
            testResults={testResults}
            onAddModel={() => openAddModel(undefined, 'batch')}
            onEditModel={(m) => {
              setEditingModel(m)
              setModelDialogOpen(true)
            }}
            onToggleEnabled={(m, en) => void handleToggleEnabled(m, en)}
            onTestModel={(m) => void handleTestModel(m)}
            onDeleteModel={(m) => setPendingDeleteModel(m)}
          />
        )}

        {subTab === 'channels' && (
          <ModelChannelsTab
            channels={registry.channels}
            presets={registry.provider_presets}
            onAddChannel={openAddChannel}
            onEditChannel={(ch) => {
              setEditingChannel(ch)
              setChannelDialogOpen(true)
            }}
            onImportFromChannel={(ch) => openAddModel(ch.id, 'batch')}
            onDeleteChannel={(ch) => setPendingDeleteChannel(ch)}
          />
        )}

        {subTab === 'defaults' && (
          <ModelDefaultsTab
            ref={defaultsRef}
            managedByParent
            registry={registry}
            onSaved={(nextRegistry) => {
              setRegistry(nextRegistry)
              flash(true, '默认配置与运行参数已保存')
            }}
            onOpenLibrary={() => setSubTab('library')}
            onDirtyChange={onDirtyChange}
            onFooterStateChange={setDefaultsState}
          />
        )}
      </div>

      <ChannelEditorDialog
        open={channelDialogOpen}
        editingChannel={editingChannel}
        presets={registry.provider_presets}
        existingChannelIds={registry.channels.map((c) => c.id)}
        initialPresetId={initialChannelPreset}
        defaultChatNeedsSetup={defaultChatNeedsSetup}
        onClose={() => setChannelDialogOpen(false)}
        onSaved={(nextRegistry, channelId, importedCount = 0) => {
          setRegistry(nextRegistry)
          if (importedCount > 0) {
            flash(true, `渠道已保存并导入 ${importedCount} 个模型`)
          } else {
            flash(true, editingChannel ? '渠道已更新' : '渠道已添加，可点击「添加模型」导入可用模型')
          }
          if (!editingChannel) {
            setModelInitialChannelId(channelId)
          }
        }}
        onOpenNetworkSettings={onNavigateSection ? () => onNavigateSection('network') : undefined}
      />

      <ModelEditorDialog
        open={modelDialogOpen}
        editingModel={editingModel}
        channels={registry.channels}
        initialChannelId={modelInitialChannelId}
        initialMode={modelInitialMode}
        onClose={() => setModelDialogOpen(false)}
        onSaved={(nextRegistry, message) => {
          setRegistry(nextRegistry)
          flash(true, message)
        }}
        onRequestAddChannel={() => openAddChannel('custom')}
      />

      <ModelUsageConflictDialog
        open={Boolean(conflictInfo)}
        modelLabel={conflictInfo?.label || ''}
        usage={conflictInfo?.usage || null}
        onClose={() => setConflictInfo(null)}
        onGoToDefaults={() => setSubTab('defaults')}
      />

      {pendingDeleteModel && (
        <ConfirmationDialog
          title="确认删除模型"
          description={`确定要从模型库中删除「${modelLabel(pendingDeleteModel)}」吗？删除前系统会自动检查引用关系。`}
          confirmLabel="删除"
          destructive
          onConfirm={() => void confirmDeleteModel()}
          onCancel={() => setPendingDeleteModel(null)}
        />
      )}

      {pendingDeleteChannel && (
        <ConfirmationDialog
          title="确认删除渠道"
          description={`确定要删除渠道「${pendingDeleteChannel.name}」吗？仅允许删除未绑定任何模型的渠道。`}
          confirmLabel="删除"
          destructive
          onConfirm={() => void confirmDeleteChannel()}
          onCancel={() => setPendingDeleteChannel(null)}
        />
      )}
    </SettingsPageShell>
  )
}
