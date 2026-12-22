import React, { useEffect, useState } from 'react'
import { Cpu, Key, Server, Shield, ShieldCheck, Wifi } from 'lucide-react'
import { SettingsSection, useApiStore } from '@/stores/apiStore'
import { PlatformGovernancePanel } from './agent/PlatformGovernancePanel'
import { McpServerSettingsCard } from './McpServerSettingsCard'
import { CloudAccountsView } from './settings/CloudAccountsView'
import { UnifiedServicesManager } from './settings/UnifiedServicesManager'

export { OFFICIAL_LIVE_REGIONS, OFFICIAL_REGIONS } from './settings/tencentRegions'
export type { LiveRegionConfig, RegionDomainConfig } from './settings/tencentRegions'

const NAV_ITEMS: ReadonlyArray<{
  id: SettingsSection
  label: string
  hint: string
  Icon: React.FC<{ className?: string }>
}> = [
  {
    id: 'services',
    label: '服务配置',
    hint: '统一管理各服务的多环境、鉴权、接口目录与风控策略',
    Icon: Server,
  },
  {
    id: 'accounts',
    label: '共享凭据',
    hint: '集中管理跨服务复用的云厂商主账号密钥，改一次全服务生效',
    Icon: Key,
  },
  {
    id: 'mcp_server',
    label: 'MCP 网关',
    hint: '向外部智能助手开放受控能力调用，管控权限、环境白名单与 API 范围',
    Icon: Shield,
  },
  {
    id: 'model',
    label: '模型配置',
    hint: '配置服务默认大模型接入、超时策略与降级模型池',
    Icon: Cpu,
  },
  {
    id: 'network',
    label: '网络代理',
    hint: '统一管理网页、OpenAPI 与 MCP 出站策略、代理 Fake-IP 与私网例外',
    Icon: Wifi,
  },
  {
    id: 'security',
    label: '安全策略',
    hint: '管理高危拦截关键词、审批超时策略与全局能力边界',
    Icon: ShieldCheck,
  },
]

export const SettingsPanel: React.FC = () => {
  const { settingsTarget, clearSettingsTarget } = useApiStore()
  const [activeSection, setActiveSection] = useState<SettingsSection>('services')
  const [focusServiceId, setFocusServiceId] = useState<string | undefined>(undefined)
  const [focusProfileId, setFocusProfileId] = useState<string | undefined>(undefined)

  useEffect(() => {
    if (!settingsTarget) return
    if (settingsTarget.section) {
      setActiveSection(settingsTarget.section)
    }
    if (settingsTarget.serviceId) {
      setFocusServiceId(settingsTarget.serviceId)
    }
    clearSettingsTarget()
  }, [settingsTarget, clearSettingsTarget])

  const activeNav = NAV_ITEMS.find((item) => item.id === activeSection) || NAV_ITEMS[0]

  return (
    <div className="flex h-full flex-col bg-slate-50/60 dark:bg-slate-950 overflow-hidden">
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 px-4 sm:px-6 py-2.5 shrink-0">
        <div className="flex flex-wrap items-center gap-1 rounded-lg bg-slate-100 dark:bg-slate-800/80 p-1">
          {NAV_ITEMS.map(({ id, label, Icon }) => (
            <button
              key={id}
              type="button"
              onClick={() => setActiveSection(id)}
              className={`flex items-center gap-1.5 rounded-md px-2.5 py-1.5 text-xs font-medium cursor-pointer transition-colors ${
                activeSection === id
                  ? 'bg-white dark:bg-slate-900 text-slate-900 dark:text-slate-100 shadow-xs'
                  : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
              }`}
            >
              <Icon className="h-3.5 w-3.5 shrink-0" />
              <span>{label}</span>
            </button>
          ))}
        </div>
        <span className="hidden xl:inline text-[11px] text-slate-500 dark:text-slate-400">
          {activeNav.hint}
        </span>
      </div>

      {activeSection === 'services' ? (
        <div className="flex-1 min-h-0 overflow-hidden">
          <UnifiedServicesManager
            initialServiceId={focusServiceId}
            onOpenAccounts={(profileId) => {
              setFocusProfileId(profileId)
              setActiveSection('accounts')
            }}
            onOpenNetworkSettings={() => setActiveSection('network')}
          />
        </div>
      ) : activeSection === 'accounts' ? (
        <div className="flex-1 min-h-0 overflow-hidden">
          <CloudAccountsView
            focusProfileId={focusProfileId}
            onClearFocusProfile={() => setFocusProfileId(undefined)}
            onOpenService={(serviceId) => {
              setFocusServiceId(serviceId)
              setActiveSection('services')
            }}
          />
        </div>
      ) : activeSection === 'mcp_server' ? (
        <div className="flex-1 overflow-y-auto">
          <McpServerSettingsCard />
        </div>
      ) : (
        <div className="flex-1 min-h-0 overflow-hidden">
          <PlatformGovernancePanel
            section={activeSection}
            onNavigateSection={(next) => setActiveSection(next)}
          />
        </div>
      )}
    </div>
  )
}
