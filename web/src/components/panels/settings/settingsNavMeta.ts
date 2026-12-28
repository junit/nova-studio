import type React from 'react'
import {
  Blocks,
  Box,
  Cpu,
  FlaskConical,
  Server,
  Shield,
  ShieldCheck,
  Wifi,
} from 'lucide-react'
import type { SettingsSection } from '@/stores/apiStore'

export interface SettingsNavItem {
  id: SettingsSection
  label: string
  description: string
  keywords?: string
  Icon: React.FC<{ className?: string }>
}

export interface SettingsNavGroup {
  id: string
  label: string
  items: ReadonlyArray<SettingsNavItem>
}

export const SETTINGS_NAV_GROUPS: ReadonlyArray<SettingsNavGroup> = [
  {
    id: 'foundation',
    label: '服务与接入',
    items: [
      {
        id: 'services',
        label: '服务配置',
        description: '管理已接入的云服务、业务接口与共享云账号凭据，配置运行环境、认证方式与风控规则',
        keywords: 'services api env auth accounts credentials keys 共享凭据 云账号 账号凭据',
        Icon: Server,
      },
      {
        id: 'mcp_server',
        label: 'MCP 对外网关',
        description: '将本平台接口作为 MCP 工具开放给 Cursor、Claude Code 等外部客户端调用',
        keywords: 'mcp server gateway cursor claude 对外网关 对外 mcp',
        Icon: Shield,
      },
    ],
  },
  {
    id: 'agent',
    label: '模型与工具',
    items: [
      {
        id: 'model',
        label: '模型配置',
        description: '管理大模型接入渠道与可用模型，设置默认对话、检索、读图模型及运行参数',
        keywords: 'model llm chat embedding rerank vision 渠道 默认配置',
        Icon: Cpu,
      },
      {
        id: 'extensions',
        label: 'MCP 与技能',
        description: '接入外部 MCP 工具与技能包，配置后可直接在抽屉内一键挂载到智能体',
        keywords: 'mcp skill extensions toolbox 插件 扩展与技能 扩展技能',
        Icon: Blocks,
      },
      {
        id: 'sandbox',
        label: '沙箱环境',
        description: '查看代码执行与隔离浏览器的运行状态，调整超时时间、预热池与保活时长',
        keywords: 'sandbox python browser docker 预热池',
        Icon: Box,
      },
    ],
  },
  {
    id: 'governance',
    label: '安全与运维',
    items: [
      {
        id: 'network',
        label: '网络访问',
        description: '管理联网搜索、网页读取与浏览器可访问的域名范围，以及代理和内网例外规则',
        keywords: 'network proxy web search browser domain 网络代理',
        Icon: Wifi,
      },
      {
        id: 'security',
        label: '安全策略',
        description: '设置全局能力开关、高危接口拦截词、人工审批超时规则、API Key 作用域与全站限流',
        keywords: 'security approval keywords api key rate limit 能力权限 审批 限流 密钥 作用域',
        Icon: ShieldCheck,
      },
      {
        id: 'evals',
        label: '评测追踪',
        description: '回放测试智能体的回答质量并对比不同模型效果，或将运行链路导出到外部监控平台',
        keywords: 'evals replay tracing otlp langfuse 可观测 评测',
        Icon: FlaskConical,
      },
    ],
  },
]

export const SETTINGS_NAV_ITEMS: ReadonlyArray<SettingsNavItem> = SETTINGS_NAV_GROUPS.flatMap(
  (group) => group.items,
)

export const SETTINGS_SECTION_META: Record<SettingsSection, SettingsNavItem> = {
  ...SETTINGS_NAV_ITEMS.reduce(
    (acc, item) => {
      acc[item.id] = item
      return acc
    },
    {} as Partial<Record<SettingsSection, SettingsNavItem>>,
  ),
  accounts: SETTINGS_NAV_ITEMS.find((item) => item.id === 'services')!,
} as Record<SettingsSection, SettingsNavItem>
