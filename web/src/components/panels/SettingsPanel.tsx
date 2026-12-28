import React, { useEffect, useState } from 'react'
import { Key, Server } from 'lucide-react'
import { SettingsSection, useApiStore } from '@/stores/apiStore'
import { readAppStorage, writeAppStorage } from '@/lib/storage'
import { ConfirmationDialog } from '@/components/common/ConfirmationDialog'
import { PlatformGovernancePanel } from './agent/PlatformGovernancePanel'
import { ExtensionsCenterPanel } from './ExtensionsCenterPanel'
import { McpServerSettingsCard } from './McpServerSettingsCard'
import { CloudAccountsView } from './settings/CloudAccountsView'
import { EvalReplayPanel } from './settings/EvalReplayPanel'
import { SandboxSettingsPanel } from './settings/SandboxSettingsPanel'
import { SETTINGS_NAV_GROUPS, SETTINGS_NAV_ITEMS } from './settings/settingsNavMeta'
import { UnifiedServicesManager } from './settings/UnifiedServicesManager'

export { OFFICIAL_LIVE_REGIONS, OFFICIAL_REGIONS } from './settings/tencentRegions'
export type { LiveRegionConfig, RegionDomainConfig } from './settings/tencentRegions'

const SETTINGS_SECTION_STORAGE_KEY = 'settings_active_section'
const VALID_SETTINGS_SECTIONS = new Set<SettingsSection>(SETTINGS_NAV_ITEMS.map((item) => item.id))

function readInitialSettingsSection(): SettingsSection {
  try {
    if (typeof localStorage === 'undefined') return 'services'
    const saved = readAppStorage(localStorage, SETTINGS_SECTION_STORAGE_KEY)
    if (saved === 'accounts') return 'services'
    if (saved && VALID_SETTINGS_SECTIONS.has(saved as SettingsSection)) {
      return saved as SettingsSection
    }
  } catch {
    // Ignore storage access errors in restricted environments.
  }
  return 'services'
}

function readInitialServicesSubTab(): 'services' | 'accounts' {
  try {
    if (typeof localStorage === 'undefined') return 'services'
    if (readAppStorage(localStorage, SETTINGS_SECTION_STORAGE_KEY) === 'accounts') {
      return 'accounts'
    }
  } catch {
    // Ignore storage access errors in restricted environments.
  }
  return 'services'
}

function isGovernanceSection(s: SettingsSection): boolean {
  return s === 'network' || s === 'security'
}

export const SettingsPanel: React.FC = () => {
  const { settingsTarget, clearSettingsTarget, setSettingsDirty } = useApiStore()
  const [activeSection, setActiveSection] = useState<SettingsSection>(readInitialSettingsSection)
  const [servicesSubTab, setServicesSubTab] = useState<'services' | 'accounts'>(readInitialServicesSubTab)
  const [focusServiceId, setFocusServiceId] = useState<string | undefined>(undefined)
  const [focusProfileId, setFocusProfileId] = useState<string | undefined>(undefined)
  const [evalsSubTab, setEvalsSubTab] = useState<'evals' | 'tracing'>('evals')
  const [extensionsTab, setExtensionsTab] = useState<'mcp' | 'skill_package'>('mcp')
  const [focusExtensionAssetId, setFocusExtensionAssetId] = useState<string | undefined>(undefined)
  const [openNetworkDeployment, setOpenNetworkDeployment] = useState(false)
  const [sectionDirty, setSectionDirty] = useState(false)
  const [pendingNav, setPendingNav] = useState<{
    section: SettingsSection
    subTab?: 'services' | 'accounts'
    serviceId?: string
    openDeployment?: boolean
  } | null>(null)

  useEffect(() => {
    setSettingsDirty(sectionDirty)
  }, [sectionDirty, setSettingsDirty])

  useEffect(() => {
    return () => {
      setSettingsDirty(false)
    }
  }, [setSettingsDirty])

  const requestSectionChange = (
    next: SettingsSection,
    opts?: { subTab?: 'services' | 'accounts'; serviceId?: string; openDeployment?: boolean },
  ) => {
    const normalizedSection: SettingsSection = next === 'accounts' ? 'services' : next
    const normalizedSubTab: 'services' | 'accounts' | undefined =
      next === 'accounts' ? 'accounts' : opts?.subTab

    if (normalizedSection === activeSection) {
      if (normalizedSubTab) setServicesSubTab(normalizedSubTab)
      if (opts?.serviceId) setFocusServiceId(opts.serviceId)
      if (typeof opts?.openDeployment === 'boolean') setOpenNetworkDeployment(opts.openDeployment)
      return
    }
    const stayInGovernance = isGovernanceSection(activeSection) && isGovernanceSection(normalizedSection)
    if (sectionDirty && !stayInGovernance) {
      setPendingNav({
        section: normalizedSection,
        subTab: normalizedSubTab,
        serviceId: opts?.serviceId,
        openDeployment: opts?.openDeployment,
      })
      return
    }
    if (!stayInGovernance) {
      setSectionDirty(false)
    }
    setActiveSection(normalizedSection)
    if (normalizedSubTab) setServicesSubTab(normalizedSubTab)
    if (opts?.serviceId) setFocusServiceId(opts.serviceId)
    setOpenNetworkDeployment(Boolean(normalizedSection === 'network' && opts?.openDeployment))
  }

  useEffect(() => {
    try {
      if (typeof localStorage !== 'undefined') {
        const persistedValue =
          activeSection === 'services' && servicesSubTab === 'accounts' ? 'accounts' : activeSection
        writeAppStorage(localStorage, SETTINGS_SECTION_STORAGE_KEY, persistedValue)
      }
    } catch {
      // Ignore storage access errors in restricted environments.
    }
  }, [activeSection, servicesSubTab])

  useEffect(() => {
    if (!settingsTarget) return
    if (settingsTarget.section === 'accounts') {
      requestSectionChange('accounts', { serviceId: settingsTarget.serviceId })
    } else if (settingsTarget.section === 'services') {
      requestSectionChange('services', {
        subTab: settingsTarget.subTab === 'accounts' ? 'accounts' : 'services',
        serviceId: settingsTarget.serviceId,
      })
    } else if (settingsTarget.section === 'network') {
      requestSectionChange('network', { openDeployment: Boolean(settingsTarget.openDeployment) })
    } else if (settingsTarget.section) {
      requestSectionChange(settingsTarget.section, { serviceId: settingsTarget.serviceId })
    }
    if (settingsTarget.section === 'evals' && (settingsTarget.subTab === 'tracing' || settingsTarget.subTab === 'evals')) {
      setEvalsSubTab(settingsTarget.subTab)
    }
    if (settingsTarget.section === 'extensions') {
      if (settingsTarget.subTab === 'mcp' || settingsTarget.subTab === 'skill_package') {
        setExtensionsTab(settingsTarget.subTab)
      }
      if (settingsTarget.extensionAssetId) {
        setFocusExtensionAssetId(settingsTarget.extensionAssetId)
      }
    }
    clearSettingsTarget()
  }, [settingsTarget, clearSettingsTarget, activeSection])

  return (
    <div className="flex h-full flex-col lg:flex-row bg-slate-50/60 dark:bg-slate-950 overflow-hidden">
      {/* Mobile / tablet compact single-row nav */}
      <div className="flex lg:hidden items-center gap-1 overflow-x-auto overflow-y-hidden border-b border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 px-3 py-2 shrink-0 [scrollbar-width:none] [-ms-overflow-style:none] [&::-webkit-scrollbar]:hidden">
        {SETTINGS_NAV_ITEMS.map(({ id, label, Icon }) => {
          const active = activeSection === id
          return (
            <button
              key={id}
              type="button"
              onClick={() => requestSectionChange(id)}
              className={`inline-flex shrink-0 items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-xs font-medium cursor-pointer transition-colors ${
                active
                  ? 'bg-blue-50/90 text-blue-700 font-semibold dark:bg-blue-950/50 dark:text-blue-300'
                  : 'text-slate-600 dark:text-slate-400 hover:bg-slate-100/80 hover:text-slate-900 dark:hover:bg-slate-800/60 dark:hover:text-slate-200'
              }`}
            >
              <Icon className="h-3.5 w-3.5 shrink-0" />
              <span>{label}</span>
              {active && sectionDirty && (
                <span className="h-1.5 w-1.5 rounded-full bg-amber-500" title="有未保存更改" />
              )}
            </button>
          )
        })}
      </div>

      {/* Desktop left grouped navigation */}
      <nav
        aria-label="系统配置导航"
        className="hidden lg:flex w-52 shrink-0 flex-col border-r border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 overflow-y-auto px-3 py-4 space-y-5"
      >
        {SETTINGS_NAV_GROUPS.map((group) => (
          <div key={group.id} className="space-y-1">
            <div className="px-2.5 pb-1 text-[11px] font-medium text-slate-400 dark:text-slate-500">
              {group.label}
            </div>
            {group.items.map(({ id, label, description, Icon }) => {
              const active = activeSection === id
              return (
                <button
                  key={id}
                  type="button"
                  title={description}
                  aria-current={active ? 'page' : undefined}
                  onClick={() => requestSectionChange(id)}
                  className={`w-full flex items-center gap-2.5 rounded-lg px-2.5 py-2 text-xs transition-colors cursor-pointer ${
                    active
                      ? 'bg-blue-50/90 text-blue-700 font-semibold dark:bg-blue-950/50 dark:text-blue-300'
                      : 'text-slate-600 hover:bg-slate-100/80 hover:text-slate-900 dark:text-slate-400 dark:hover:bg-slate-800/60 dark:hover:text-slate-200'
                  }`}
                >
                  <Icon className="h-3.5 w-3.5 shrink-0" />
                  <span className="truncate">{label}</span>
                  {active && sectionDirty && (
                    <span className="ml-auto h-1.5 w-1.5 shrink-0 rounded-full bg-amber-500" title="有未保存更改" />
                  )}
                </button>
              )
            })}
          </div>
        ))}
      </nav>

      {/* Right content area */}
      <div className="flex-1 min-w-0 min-h-0 overflow-hidden">
        {activeSection === 'services' || activeSection === 'accounts' ? (
          <div className="flex h-full flex-col overflow-hidden">
            <div className="flex items-center gap-1 border-b border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 px-4 py-2 shrink-0">
              <button
                type="button"
                onClick={() => setServicesSubTab('services')}
                className={`inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-medium transition-colors cursor-pointer ${
                  servicesSubTab === 'services'
                    ? 'bg-blue-50 text-blue-700 font-semibold dark:bg-blue-950/50 dark:text-blue-300'
                    : 'text-slate-600 hover:bg-slate-100 hover:text-slate-900 dark:text-slate-400 dark:hover:bg-slate-800 dark:hover:text-slate-200'
                }`}
              >
                <Server className="h-3.5 w-3.5" />
                <span>服务清单</span>
              </button>
              <button
                type="button"
                onClick={() => setServicesSubTab('accounts')}
                className={`inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-medium transition-colors cursor-pointer ${
                  servicesSubTab === 'accounts'
                    ? 'bg-blue-50 text-blue-700 font-semibold dark:bg-blue-950/50 dark:text-blue-300'
                    : 'text-slate-600 hover:bg-slate-100 hover:text-slate-900 dark:text-slate-400 dark:hover:bg-slate-800 dark:hover:text-slate-200'
                }`}
              >
                <Key className="h-3.5 w-3.5" />
                <span>共享账号凭据</span>
              </button>
            </div>
            <div className="flex-1 min-h-0 overflow-hidden">
              {servicesSubTab === 'accounts' ? (
                <CloudAccountsView
                  focusProfileId={focusProfileId}
                  onClearFocusProfile={() => setFocusProfileId(undefined)}
                  onOpenService={(serviceId) => {
                    setFocusServiceId(serviceId)
                    setServicesSubTab('services')
                  }}
                />
              ) : (
                <UnifiedServicesManager
                  initialServiceId={focusServiceId}
                  onOpenAccounts={(profileId) => {
                    setFocusProfileId(profileId)
                    setServicesSubTab('accounts')
                  }}
                  onOpenNetworkSettings={() => requestSectionChange('network')}
                />
              )}
            </div>
          </div>
        ) : activeSection === 'mcp_server' ? (
          <McpServerSettingsCard onDirtyChange={setSectionDirty} />
        ) : activeSection === 'extensions' ? (
          <ExtensionsCenterPanel
            initialTab={extensionsTab}
            focusAssetId={focusExtensionAssetId}
            onClearFocusAsset={() => setFocusExtensionAssetId(undefined)}
            onDirtyChange={setSectionDirty}
          />
        ) : activeSection === 'sandbox' ? (
          <SandboxSettingsPanel
            onDirtyChange={setSectionDirty}
            onOpenNetworkSettings={() => requestSectionChange('network')}
            onOpenSecuritySettings={() => requestSectionChange('security')}
          />
        ) : activeSection === 'evals' ? (
          <EvalReplayPanel initialSubTab={evalsSubTab} onDirtyChange={setSectionDirty} />
        ) : (
          <PlatformGovernancePanel
            section={activeSection}
            defaultOpenDeployment={openNetworkDeployment}
            onNavigateSection={(next) => requestSectionChange(next)}
            onDirtyChange={setSectionDirty}
          />
        )}
      </div>

      {pendingNav && (
        <ConfirmationDialog
          title="放弃当前页面的未保存更改？"
          description="切换配置模块将卸载当前页面，未保存的修改将会丢失。"
          confirmLabel="放弃并切换"
          destructive
          onCancel={() => setPendingNav(null)}
          onConfirm={() => {
            const next = pendingNav
            setPendingNav(null)
            setSectionDirty(false)
            setActiveSection(next.section)
            if (next.subTab) setServicesSubTab(next.subTab)
            if (next.serviceId) setFocusServiceId(next.serviceId)
            setOpenNetworkDeployment(Boolean(next.section === 'network' && next.openDeployment))
          }}
        />
      )}
    </div>
  )
}
