import React from 'react'
import {
  Cloud,
  Download,
  KeyRound,
  Pencil,
  Plus,
  Server,
  Trash2,
  Wrench,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import type { ModelChannelItem, ProviderPresetItem } from '@/lib/model-registry'

interface Props {
  channels: ModelChannelItem[]
  presets: ProviderPresetItem[]
  onAddChannel: (presetId?: string) => void
  onEditChannel: (channel: ModelChannelItem) => void
  onImportFromChannel: (channel: ModelChannelItem) => void
  onDeleteChannel: (channel: ModelChannelItem) => void
}

function channelMeta(ch: ModelChannelItem) {
  const type = (ch.provider_type || '').toLowerCase()
  if (type === 'ollama') {
    return {
      label: '本地',
      badge: 'bg-emerald-50 text-emerald-700 border-emerald-200/80 dark:bg-emerald-950/40 dark:text-emerald-300 dark:border-emerald-900/60',
      Icon: Server,
    }
  }
  if (type === 'custom' || !ch.is_builtin) {
    return {
      label: '自定义网关',
      badge: 'bg-slate-100 text-slate-600 border-slate-200 dark:bg-slate-800 dark:text-slate-300 dark:border-slate-700',
      Icon: Wrench,
    }
  }
  return {
    label: '云端厂商',
    badge: 'bg-blue-50 text-blue-700 border-blue-200/80 dark:bg-blue-950/40 dark:text-blue-300 dark:border-blue-900/60',
    Icon: Cloud,
  }
}

export const ModelChannelsTab: React.FC<Props> = ({
  channels,
  presets,
  onAddChannel,
  onEditChannel,
  onImportFromChannel,
  onDeleteChannel,
}) => {
  const existingIds = new Set(channels.map((c) => c.id.toLowerCase()))
  const quickAddPresets = presets.filter((p) => p.id !== 'custom' && !existingIds.has(p.id.toLowerCase()))

  return (
    <div className="space-y-4">
      <div className="overflow-hidden rounded-xl border border-slate-200/90 bg-white shadow-2xs dark:border-slate-800 dark:bg-slate-900">
        <div className="border-b border-slate-100 px-4 py-3 dark:border-slate-800">
          <h4 className="text-xs font-semibold text-slate-900 dark:text-slate-100">已配置渠道</h4>
          <p className="mt-0.5 text-[11px] text-slate-500 dark:text-slate-400">
            每个渠道只需填写一次 Base URL 与 API Key，即可批量导入对话 / 向量 / 重排 / 视觉模型。
          </p>
        </div>

        {channels.length === 0 ? (
          <div className="flex flex-col items-center justify-center px-4 py-12 text-center">
            <p className="text-xs font-medium text-slate-600 dark:text-slate-300">尚未配置任何模型渠道</p>
            <p className="mt-1 text-[11px] text-slate-400">添加一个云端厂商或自定义网关后，即可批量导入模型。</p>
            <Button
              type="button"
              size="sm"
              onClick={() => onAddChannel('custom')}
              className="mt-4 h-8 gap-1.5 bg-blue-600 text-xs text-white hover:bg-blue-500 cursor-pointer"
            >
              <Plus className="h-3.5 w-3.5" />
              <span>新增渠道</span>
            </Button>
          </div>
        ) : (
          <div className="divide-y divide-slate-100 dark:divide-slate-800">
            {channels.map((ch) => {
              const meta = channelMeta(ch)
              const Icon = meta.Icon
              return (
                <div
                  key={ch.id}
                  className="flex flex-wrap items-center justify-between gap-3 px-4 py-3 transition-colors hover:bg-slate-50/60 dark:hover:bg-slate-800/30"
                >
                  <div className="flex min-w-0 flex-1 items-start gap-3">
                    <span className="mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-slate-100 text-slate-600 dark:bg-slate-800 dark:text-slate-300">
                      <Icon className="h-4 w-4" />
                    </span>
                    <div className="min-w-0 flex-1 space-y-1">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="truncate text-xs font-semibold text-slate-900 dark:text-slate-100">
                          {ch.name}
                        </span>
                        <span className={`shrink-0 rounded border px-1.5 py-0.2 text-[10px] font-medium ${meta.badge}`}>
                          {meta.label}
                        </span>
                        <span className="rounded bg-slate-100 px-1.5 py-0.2 text-[10px] tabular-nums text-slate-600 dark:bg-slate-800 dark:text-slate-300">
                          {ch.models_count} 个模型
                        </span>
                      </div>
                      <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px] text-slate-500 dark:text-slate-400">
                        <span className="max-w-md truncate font-mono">{ch.base_url || '未设置 Base URL'}</span>
                        <span className="text-slate-300 dark:text-slate-700">·</span>
                        <span
                          className={`inline-flex items-center gap-1 rounded px-1.5 py-0.2 text-[10px] ${
                            ch.has_api_key
                              ? 'bg-emerald-50 text-emerald-700 dark:bg-emerald-950/40 dark:text-emerald-300'
                              : 'bg-slate-100 text-slate-600 dark:bg-slate-800 dark:text-slate-300'
                          }`}
                        >
                          <KeyRound className="h-2.5 w-2.5" />
                          {ch.has_api_key ? `已保存 ${ch.api_key_masked}` : '免密钥 / 未填密钥'}
                        </span>
                        <span className="text-slate-300 dark:text-slate-700">·</span>
                        <span className="font-mono text-[10px]">{ch.api_protocol || 'auto'}</span>
                      </div>
                    </div>
                  </div>

                  <div className="flex shrink-0 items-center gap-1">
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      onClick={() => onImportFromChannel(ch)}
                      className="h-7 gap-1 px-2.5 text-[11px] cursor-pointer"
                    >
                      <Download className="h-3 w-3" />
                      <span>拉取模型</span>
                    </Button>
                    <button
                      type="button"
                      onClick={() => onEditChannel(ch)}
                      title="编辑渠道"
                      aria-label={`编辑 ${ch.name}`}
                      className="cursor-pointer rounded-lg p-1.5 text-slate-500 hover:bg-slate-100 hover:text-slate-900 dark:text-slate-400 dark:hover:bg-slate-800 dark:hover:text-slate-100"
                    >
                      <Pencil className="h-3.5 w-3.5" />
                    </button>
                    <button
                      type="button"
                      onClick={() => onDeleteChannel(ch)}
                      title="删除渠道"
                      aria-label={`删除 ${ch.name}`}
                      className="cursor-pointer rounded-lg p-1.5 text-slate-500 hover:bg-rose-50 hover:text-rose-600 dark:text-slate-400 dark:hover:bg-rose-950/40 dark:hover:text-rose-400"
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </button>
                  </div>
                </div>
              )
            })}
          </div>
        )}
      </div>

      {quickAddPresets.length > 0 && (
        <div className="rounded-xl border border-slate-200/90 bg-white p-4 shadow-2xs dark:border-slate-800 dark:bg-slate-900">
          <div className="mb-2.5 text-xs font-semibold text-slate-700 dark:text-slate-200">
            快捷添加常用厂商
          </div>
          <div className="flex flex-wrap gap-2">
            {quickAddPresets.map((preset) => (
              <button
                key={preset.id}
                type="button"
                onClick={() => onAddChannel(preset.id)}
                className="inline-flex cursor-pointer items-center gap-1.5 rounded-lg border border-slate-200 bg-slate-50/70 px-3 py-1.5 text-xs font-medium text-slate-700 transition-colors hover:border-blue-400 hover:bg-blue-50/60 hover:text-blue-700 dark:border-slate-700 dark:bg-slate-950/50 dark:text-slate-300 dark:hover:border-blue-600 dark:hover:text-blue-300"
              >
                <Plus className="h-3 w-3" />
                <span>{preset.name}</span>
              </button>
            ))}
          </div>
        </div>
      )}
    </div>
  )
}
