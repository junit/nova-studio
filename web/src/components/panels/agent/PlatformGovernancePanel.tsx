import { useEffect, useRef, useState } from 'react'
import { Loader2, RefreshCw, ShieldAlert } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { ConfirmationDialog } from '@/components/common/ConfirmationDialog'
import { usePlatformGovernanceForm } from '@/hooks/usePlatformGovernanceForm'
import { CapabilitySettings } from './CapabilitySettings'
import { type WebSearchSettingsCardHandle } from './WebSearchSettingsCard'
import {
  PlatformSecuritySettings,
  type PlatformSecuritySettingsHandle,
} from './PlatformSecuritySettings'
import { AuthGovernanceSettingsCard } from '../settings/AuthGovernanceSettingsCard'
import { TenantAuditLogCard } from '../settings/TenantAuditLogCard'
import { TenantQuotaAndCostCard } from '../settings/TenantQuotaAndCostCard'
import { ModelManagementPanel } from '../settings/models/ModelManagementPanel'
import { SettingsPageShell, SettingsStickyFooter } from '../settings/SettingsPageShell'
import { SETTINGS_SECTION_META } from '../settings/settingsNavMeta'

export type PlatformGovernanceSection = 'model' | 'network' | 'security'

export function PlatformGovernancePanel(props: {
  section: PlatformGovernanceSection
  defaultOpenDeployment?: boolean
  onNavigateSection?: (next: PlatformGovernanceSection) => void
  onDirtyChange?: (dirty: boolean) => void
}) {
  if (props.section === 'model') {
    return (
      <ModelManagementPanel
        onNavigateSection={props.onNavigateSection}
        onDirtyChange={props.onDirtyChange}
      />
    )
  }
  return (
    <PlatformNetworkSecurityPanel
      section={props.section}
      defaultOpenDeployment={props.defaultOpenDeployment}
      onNavigateSection={props.onNavigateSection}
      onDirtyChange={props.onDirtyChange}
    />
  )
}

function PlatformNetworkSecurityPanel({
  section,
  defaultOpenDeployment = false,
  onNavigateSection,
  onDirtyChange,
}: {
  section: 'network' | 'security'
  defaultOpenDeployment?: boolean
  onNavigateSection?: (next: PlatformGovernanceSection) => void
  onDirtyChange?: (dirty: boolean) => void
}) {
  const [confirmReload, setConfirmReload] = useState(false)
  const securityRef = useRef<PlatformSecuritySettingsHandle>(null)
  const webSearchRef = useRef<WebSearchSettingsCardHandle>(null)
  const [securityDirty, setSecurityDirty] = useState(false)
  const [webSearchDirty, setWebSearchDirty] = useState(false)
  const [savingSecurity, setSavingSecurity] = useState(false)
  const [savingWebSearch, setSavingWebSearch] = useState(false)
  const [securityNotice, setSecurityNotice] = useState<{ ok: boolean; text: string } | null>(null)
  const {
    requests,
    model,
    catalog,
    draft,
    setDraft,
    loading,
    forbidden,
    saving,
    error,
    errorField,
    conflict,
    notice,
    policyDirty,
    deploymentDirty,
    changed,
    performReload,
    save,
  } = usePlatformGovernanceForm({
    onValidationError: (page) => {
      const nextSection: PlatformGovernanceSection =
        page === 'web' ? 'network' : page === 'capabilities' ? 'security' : 'model'
      onNavigateSection?.(nextSection)
    },
    onSaveError: (page) => {
      const nextSection: PlatformGovernanceSection =
        page === 'web' ? 'network' : page === 'capabilities' ? 'security' : 'model'
      onNavigateSection?.(nextSection)
    },
  })

  useEffect(() => {
    const abort = requests.current
    return () => {
      abort.forEach((c) => c.abort())
    }
  }, [requests])

  useEffect(() => {
    onDirtyChange?.(Boolean(policyDirty || deploymentDirty || securityDirty || webSearchDirty))
  }, [policyDirty, deploymentDirty, securityDirty, webSearchDirty, onDirtyChange])

  useEffect(() => {
    if (section !== 'security') {
      setSecurityNotice(null)
    }
  }, [section])

  if (loading) {
    return (
      <div className="w-full p-6 flex items-center gap-2 text-sm text-slate-500 dark:text-slate-400" role="status">
        <Loader2 className="h-4 w-4 animate-spin" />
        <span>正在加载全局平台配置…</span>
      </div>
    )
  }

  if (forbidden) {
    return (
      <div className="mx-auto max-w-2xl p-8 text-center space-y-3">
        <ShieldAlert className="mx-auto h-8 w-8 text-amber-500" />
        <h3 className="text-base font-semibold text-slate-900 dark:text-slate-100">仅管理员可管理全局平台策略</h3>
        <p className="text-sm text-slate-500 dark:text-slate-400">
          模型配置、网络访问与安全策略仅对管理员开放。如需调整联系系统管理员处理。
        </p>
      </div>
    )
  }

  if (!model || !catalog || !draft) {
    return (
      <div className="w-full p-6 space-y-3">
        <p role="alert" className="text-sm text-rose-600 dark:text-rose-400">
          {error || '未能载入全局配置'}
        </p>
        <Button type="button" variant="outline" size="sm" onClick={performReload}>
          <RefreshCw className="mr-1.5 h-3.5 w-3.5" />
          重新载入
        </Button>
      </div>
    )
  }

  const isBusySaving = saving || savingSecurity || savingWebSearch
  const govDirty = policyDirty || deploymentDirty
  const hasSecurityPending = section === 'security' && securityDirty
  const hasWebSearchPending = section === 'network' && webSearchDirty
  const canSave = govDirty || hasSecurityPending || hasWebSearchPending

  async function handleUnifiedSave() {
    if (isBusySaving) return
    setSecurityNotice(null)
    const shouldSaveGov = govDirty
    const shouldSaveSec = section === 'security' && securityDirty
    const shouldSaveWebSearch = section === 'network' && webSearchDirty
    if (shouldSaveGov) {
      await save({ activate: false })
    }
    if (shouldSaveWebSearch && webSearchRef.current) {
      setSavingWebSearch(true)
      try {
        await webSearchRef.current.save()
      } finally {
        setSavingWebSearch(false)
      }
    }
    if (shouldSaveSec && securityRef.current) {
      setSavingSecurity(true)
      try {
        const ok = await securityRef.current.save()
        if (!shouldSaveGov) {
          setSecurityNotice(
            ok
              ? { ok: true, text: '安全策略已保存。' }
              : { ok: false, text: '部分安全策略保存失败，请查看卡片内提示。' },
          )
        } else if (!ok) {
          setSecurityNotice({ ok: false, text: '能力权限已处理，部分安全规则保存失败，请查看卡片内提示。' })
        }
      } finally {
        setSavingSecurity(false)
      }
    }
  }

  function handleUnifiedReload() {
    setSecurityNotice(null)
    performReload()
    if (section === 'security') {
      securityRef.current?.reload()
    }
  }

  const pageHeader =
    section === 'network'
      ? {
          title: SETTINGS_SECTION_META.network.label,
          description: SETTINGS_SECTION_META.network.description,
        }
      : {
          title: SETTINGS_SECTION_META.security.label,
          description: SETTINGS_SECTION_META.security.description,
        }

  const footerNode = (
    <SettingsStickyFooter
      status={
        isBusySaving ? (
          <span className="inline-flex items-center gap-2 text-slate-500 dark:text-slate-400">
            <Loader2 className="h-3.5 w-3.5 animate-spin" />
            正在保存配置……
          </span>
        ) : error ? (
          <span role="alert" className="text-rose-600 dark:text-rose-400">
            {error}
            {conflict ? '（配置已被其他管理员更新，请重新载入）' : ''}
          </span>
        ) : securityNotice ? (
          <span
            role={securityNotice.ok ? 'status' : 'alert'}
            className={securityNotice.ok ? 'text-emerald-700 dark:text-emerald-400' : 'text-rose-600 dark:text-rose-400'}
          >
            {securityNotice.text}
          </span>
        ) : notice ? (
          <span role="status" className="text-emerald-700 dark:text-emerald-400">
            {notice}
          </span>
        ) : canSave ? (
          <span className="text-amber-700 dark:text-amber-400">有未保存的全局配置更改</span>
        ) : (
          <span className="text-slate-400 dark:text-slate-500">当前设置已与服务端同步</span>
        )
      }
      actions={
        <>
          {(canSave || conflict || error) && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={isBusySaving}
              onClick={() => (canSave ? setConfirmReload(true) : handleUnifiedReload())}
              className="h-8 text-xs cursor-pointer"
            >
              <RefreshCw className="mr-1.5 h-3.5 w-3.5" />
              重新载入
            </Button>
          )}
          <Button
            type="button"
            size="sm"
            disabled={isBusySaving || !canSave || conflict}
            onClick={() => void handleUnifiedSave()}
            className="h-8 text-xs cursor-pointer"
          >
            {isBusySaving && <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />}
            {isBusySaving ? '保存中…' : '保存更改'}
          </Button>
        </>
      }
    />
  )

  return (
    <div className="flex h-full min-h-0 flex-col">
      <SettingsPageShell
        title={pageHeader.title}
        description={pageHeader.description}
        footer={footerNode}
      >
        <div className="space-y-4">
          {section === 'network' && (
            <CapabilitySettings
              catalog={catalog}
              draft={draft}
              page="web"
              onPageChange={() => onNavigateSection?.('network')}
              disabled={isBusySaving}
              errorField={errorField}
              defaultOpenDeployment={defaultOpenDeployment}
              hideCapabilityWebLink
              webSearchRef={webSearchRef}
              onWebSearchDirtyChange={setWebSearchDirty}
              onSaveAllWebSearch={handleUnifiedSave}
              onChange={(next) => {
                changed()
                setDraft(next)
              }}
            />
          )}

          {section === 'security' && (
            <>
              <CapabilitySettings
                catalog={catalog}
                draft={draft}
                page="capabilities"
                onPageChange={() => onNavigateSection?.('network')}
                disabled={isBusySaving}
                errorField={errorField}
                hideCapabilityWebLink
                onChange={(next) => {
                  changed()
                  setDraft(next)
                }}
              />
              <PlatformSecuritySettings
                ref={securityRef}
                disabled={isBusySaving}
                managedByParent
                onDirtyChange={setSecurityDirty}
              />
              <AuthGovernanceSettingsCard />
              <TenantQuotaAndCostCard />
              <TenantAuditLogCard />
            </>
          )}
        </div>
      </SettingsPageShell>

      {confirmReload && (
        <ConfirmationDialog
          title="重新载入并放弃更改？"
          description="将从服务器重新读取最新全局配置，并放弃当前未保存的修改。"
          confirmLabel="放弃并重新载入"
          destructive
          onCancel={() => setConfirmReload(false)}
          onConfirm={() => {
            setConfirmReload(false)
            handleUnifiedReload()
          }}
        />
      )}
    </div>
  )
}
