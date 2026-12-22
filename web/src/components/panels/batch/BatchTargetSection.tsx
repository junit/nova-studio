import React, { useState } from 'react'
import {
  ChevronDown,
  ChevronUp,
  Download,
  Globe2,
  Layers,
  Loader2,
  Sparkles,
  TableProperties,
  Trash2,
  X,
} from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import {
  ApiMeta,
  CloudService,
  getCleanApiName,
  normalizeApiTreeSegments,
} from '@/stores/apiStore'
import { BatchPreset } from '@/stores/batchStore'
import { authHeaders, downloadWithAuth } from '@/lib/auth'
import { getServiceProtocolMeta } from '@/lib/protocol-ui-adapters'
import { getApiHttpMethod, getMethodBadgeClasses } from '@/lib/workbench-protocol'

const getPresetBadgeColor = (color: string) => {
  switch (color) {
    case 'rose':
      return 'bg-rose-50 text-rose-700 border border-rose-200 dark:bg-rose-950/60 dark:text-rose-400 dark:border-rose-900'
    case 'amber':
      return 'bg-amber-50 text-amber-700 border border-amber-200 dark:bg-amber-950/60 dark:text-amber-400 dark:border-amber-900'
    case 'blue':
      return 'bg-blue-50 text-blue-700 border border-blue-200 dark:bg-blue-950/60 dark:text-blue-400 dark:border-blue-900'
    case 'emerald':
      return 'bg-emerald-50 text-emerald-700 border border-emerald-200 dark:bg-emerald-950/60 dark:text-emerald-400 dark:border-emerald-900'
    default:
      return 'bg-slate-100 text-slate-700 border border-slate-200 dark:bg-slate-800 dark:text-slate-300 dark:border-slate-700'
  }
}

export function getApiCategoryInfo(
  api: ApiMeta,
  serviceId: string,
  service?: CloudService | null
) {
  const effectiveService =
    service || ({ id: serviceId, name: serviceId, protocol: api.protocol } as CloudService)
  const segments = normalizeApiTreeSegments(api, effectiveService)
  const l1 = segments[0] || '其它分类'
  const l2 = segments.length > 1 ? segments[1] : undefined
  const fullGroup = l2 && l2 !== l1 ? `${l1} · ${l2}` : l1
  return { l1, l2, fullGroup }
}

interface BatchTargetSectionProps {
  activeServiceId: string
  activeService: CloudService | null
  apiId: string
  selectedApi: ApiMeta | null
  environmentId: string | null
  onEnvironmentChange: (envId: string | null) => void
  baseTemplateLabel: string | null
  onClearBaseTemplate: () => void
  presets: BatchPreset[]
  activePresetId: string | null
  onApplyPreset: (preset: BatchPreset) => void
  onLoadSampleRows: (rows: any[], fileName: string) => void
  itemsCount: number
  onClearItems: () => void
  onNotifyError: (msg: string) => void
  onNotifySuccess: (msg: string) => void
}

export const BatchTargetSection: React.FC<BatchTargetSectionProps> = ({
  activeServiceId,
  activeService,
  apiId,
  selectedApi,
  environmentId,
  onEnvironmentChange,
  baseTemplateLabel,
  onClearBaseTemplate,
  presets,
  activePresetId,
  onApplyPreset,
  onLoadSampleRows,
  itemsCount,
  onClearItems,
  onNotifyError,
  onNotifySuccess,
}) => {
  const [isPresetsExpanded, setIsPresetsExpanded] = useState(false)
  const [isLoadingSamples, setIsLoadingSamples] = useState(false)

  const selectedPreset = presets.find(
    (p) => p.id === activePresetId || p.api_id === apiId
  )
  const protocolMeta = getServiceProtocolMeta(activeService)
  const environments = activeService?.environments || []
  const effectiveEnvId =
    environmentId ||
    activeService?.activeEnvId ||
    environments.find((e) => e.is_active)?.id ||
    ''

  const handleDownloadDynamicTemplate = () => {
    if (!selectedApi) return
    const svc = selectedApi.service_type || activeServiceId
    const filename = `${svc}_${selectedApi.api_id}_template.csv`
    downloadWithAuth(
      `/api/batch/template/${encodeURIComponent(svc)}/${encodeURIComponent(selectedApi.api_id)}`,
      filename
    ).catch((error) => onNotifyError(error.message || '下载动态模板失败'))
  }

  const handleLoadDynamicSamples = async () => {
    if (!selectedApi || isLoadingSamples) return
    setIsLoadingSamples(true)
    try {
      const svc = selectedApi.service_type || activeServiceId
      const res = await fetch(
        `/api/batch/template/${encodeURIComponent(svc)}/${encodeURIComponent(selectedApi.api_id)}?format=json`,
        { headers: authHeaders() }
      )
      const json = await res.json().catch(() => ({}))
      if (!res.ok || json.status !== 'success' || !Array.isArray(json.rows)) {
        throw new Error(json.detail || '加载示例行失败')
      }
      onLoadSampleRows(json.rows, json.filename || `${selectedApi.api_id}_sample.csv`)
      onNotifySuccess(`已填入 ${json.rows.length} 条示例数据，可先点「预检预览」校验`)
    } catch (err: any) {
      onNotifyError(err?.message || '加载示例行失败')
    } finally {
      setIsLoadingSamples(false)
    }
  }

  return (
    <div className="space-y-3">
      {/* 选中接口上下文摘要条（接口选择统一由左侧目录树承担） */}
      <div className="flex flex-wrap items-center justify-between gap-2.5">
        <div className="flex flex-wrap items-center gap-2 min-w-0">
          <Badge
            variant="outline"
            className="font-mono text-[10px] px-1.5 py-0.5 bg-slate-100 text-slate-700 border-slate-200 dark:bg-slate-800 dark:text-slate-300 dark:border-slate-700 shrink-0"
          >
            {protocolMeta.label}
          </Badge>

          {selectedApi ? (
            <div className="flex items-center gap-2 min-w-0">
              <span
                className={`font-mono text-[10px] font-semibold px-1.5 py-0.5 rounded border shrink-0 ${getMethodBadgeClasses(
                  getApiHttpMethod(selectedApi),
                  'compact'
                )}`}
              >
                {getApiHttpMethod(selectedApi)}
              </span>
              <span className="text-sm font-bold text-slate-900 dark:text-slate-100 truncate">
                {getCleanApiName(selectedApi.name, selectedApi.command, selectedApi.action)}
              </span>
              <span
                title={selectedApi.path_template || selectedApi.command}
                className="font-mono text-[11px] text-slate-400 dark:text-slate-500 truncate hidden md:inline max-w-[260px]"
              >
                {selectedApi.path_template || selectedApi.command}
              </span>
            </div>
          ) : (
            <span className="text-xs text-slate-400">请在左侧目录选择一个接口</span>
          )}

          {environments.length > 0 && (
            <div className="flex items-center gap-1.5">
              <Globe2 className="h-3.5 w-3.5 text-slate-400 shrink-0" />
              <select
                aria-label="选择执行环境"
                value={effectiveEnvId}
                onChange={(e) => onEnvironmentChange(e.target.value || null)}
                className="h-7.5 rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800 px-2 text-xs text-slate-700 dark:text-slate-200 focus:outline-none focus:ring-2 focus:ring-blue-500 cursor-pointer max-w-[180px] truncate"
              >
                {environments.map((env) => (
                  <option key={env.id} value={env.id}>
                    {env.name} ({env.tag})
                  </option>
                ))}
              </select>
            </div>
          )}

          {baseTemplateLabel && (
            <span className="inline-flex items-center gap-1.5 h-7 px-2.5 rounded-full text-[11px] font-medium bg-indigo-50 text-indigo-700 border border-indigo-200 dark:bg-indigo-950/50 dark:text-indigo-300 dark:border-indigo-800">
              <Layers className="h-3 w-3 shrink-0" />
              <span className="truncate max-w-[200px]" title={`已继承调试模板: ${baseTemplateLabel}`}>
                模板: {baseTemplateLabel}
              </span>
              <button
                type="button"
                onClick={onClearBaseTemplate}
                className="hover:text-indigo-950 dark:hover:text-white cursor-pointer"
                title="移除继承的请求模板"
              >
                <X className="h-3 w-3" />
              </button>
            </span>
          )}
        </div>

        {/* 右侧：一键填入示例行 + 动态 CSV 模板下载 + 清空数据 */}
        <div className="flex items-center gap-1.5 shrink-0">
          {selectedApi && (
            <>
              <Button
                variant="outline"
                size="sm"
                onClick={() => void handleLoadDynamicSamples()}
                disabled={isLoadingSamples}
                className="h-7.5 gap-1.5 text-xs border-emerald-200 text-emerald-700 bg-emerald-50/50 hover:bg-emerald-100 dark:border-emerald-800 dark:text-emerald-300 dark:bg-emerald-950/30 cursor-pointer"
                title="根据当前接口 Schema 自动填入 2 条示例行，无需先下载再上传"
              >
                {isLoadingSamples ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                ) : (
                  <TableProperties className="h-3.5 w-3.5" />
                )}
                <span>填入示例行</span>
              </Button>
              <Button
                variant="outline"
                size="sm"
                onClick={handleDownloadDynamicTemplate}
                className="h-7.5 gap-1.5 text-xs border-blue-200 text-blue-700 bg-blue-50/50 hover:bg-blue-100 dark:border-blue-800 dark:text-blue-300 dark:bg-blue-950/30 cursor-pointer"
                title="根据该接口 Schema 动态生成含必填列与示例行的 CSV 模板"
              >
                <Download className="h-3.5 w-3.5" />
                <span>下载 CSV 模板</span>
              </Button>
            </>
          )}
          {itemsCount > 0 && (
            <Button
              variant="ghost"
              size="sm"
              onClick={onClearItems}
              className="h-7.5 text-xs text-slate-400 hover:text-slate-700 dark:text-slate-500 dark:hover:text-slate-300 cursor-pointer"
            >
              <Trash2 className="h-3 w-3 mr-1" />
              清空 ({itemsCount})
            </Button>
          )}
        </div>
      </div>

      {/* 仅在当前服务存在内置高频预设时渲染预设快捷区 */}
      {presets.length > 0 && (
        <div className="rounded-xl border border-slate-200/80 bg-slate-50/50 p-2.5 dark:border-slate-800 dark:bg-slate-950/40 transition-all">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <Sparkles className="h-3.5 w-3.5 text-amber-500 shrink-0" />
              <span className="text-[11px] font-bold text-slate-700 dark:text-slate-300">
                高频运维场景预设
              </span>
              <Badge
                variant="outline"
                className="text-[10px] font-mono text-slate-500 border-slate-200 dark:border-slate-800 py-0 px-1.5 h-4"
              >
                {presets.length}
              </Badge>
            </div>
            <div className="flex items-center gap-2">
              {selectedPreset && (
                <button
                  type="button"
                  onClick={() =>
                    downloadWithAuth(
                      `/api/batch/presets/${selectedPreset.id}/csv`,
                      selectedPreset.filename
                    ).catch((error) => onNotifyError(error.message || '下载失败'))
                  }
                  className="text-[11px] font-medium py-0.5 px-2 rounded-md bg-white hover:bg-slate-100 border border-slate-200 dark:bg-slate-800 dark:border-slate-700 text-slate-600 dark:text-slate-300 transition-colors flex items-center gap-1 cursor-pointer shrink-0"
                >
                  <Download className="h-3 w-3" />
                  <span className="hidden sm:inline">
                    下载「{selectedPreset.title.replace('云直播：', '').replace('批量', '')}」预设模板
                  </span>
                  <span className="sm:hidden">预设模板</span>
                </button>
              )}
              <button
                type="button"
                onClick={() => setIsPresetsExpanded(!isPresetsExpanded)}
                className="text-[11px] font-semibold text-blue-600 dark:text-blue-400 flex items-center gap-0.5 cursor-pointer px-1 py-0.5"
              >
                <span>{isPresetsExpanded ? '收起' : '展开卡片'}</span>
                {isPresetsExpanded ? (
                  <ChevronUp className="h-3.5 w-3.5" />
                ) : (
                  <ChevronDown className="h-3.5 w-3.5" />
                )}
              </button>
            </div>
          </div>

          {!isPresetsExpanded ? (
            <div className="flex items-center gap-1.5 mt-2 overflow-x-auto pb-0.5 scrollbar-thin">
              {presets.map((preset) => {
                const isSelected = activePresetId === preset.id || apiId === preset.api_id
                return (
                  <button
                    key={preset.id}
                    type="button"
                    onClick={() => onApplyPreset(preset)}
                    className={`px-2 py-0.5 rounded-lg text-[11px] font-medium flex items-center gap-1.5 transition-all cursor-pointer whitespace-nowrap shrink-0 ${
                      isSelected
                        ? 'bg-blue-600 text-white shadow-2xs font-bold'
                        : 'bg-white hover:bg-slate-100 text-slate-700 border border-slate-200 dark:bg-slate-800/80 dark:text-slate-300 dark:border-slate-700'
                    }`}
                  >
                    <span
                      className={`w-1.5 h-1.5 rounded-full shrink-0 ${
                        preset.tag_color === 'rose'
                          ? 'bg-rose-500'
                          : preset.tag_color === 'amber'
                          ? 'bg-amber-500'
                          : preset.tag_color === 'blue'
                          ? 'bg-blue-500'
                          : preset.tag_color === 'emerald'
                          ? 'bg-emerald-500'
                          : 'bg-slate-400'
                      }`}
                    />
                    <span>{preset.title.replace('云直播：', '').replace('批量', '')}</span>
                  </button>
                )
              })}
            </div>
          ) : (
            <div className="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-4 gap-2 mt-2.5 pt-2.5 border-t border-slate-200/70 dark:border-slate-800">
              {presets.map((preset) => {
                const isSelected = activePresetId === preset.id || apiId === preset.api_id
                return (
                  <div
                    key={preset.id}
                    className={`rounded-xl border p-2.5 flex flex-col justify-between transition-all ${
                      isSelected
                        ? 'border-blue-500 bg-blue-50/40 dark:bg-blue-950/30'
                        : 'border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900'
                    }`}
                  >
                    <div>
                      <div className="flex items-center justify-between mb-1">
                        <span className={`text-[10px] font-bold px-1.5 py-0.5 rounded ${getPresetBadgeColor(preset.tag_color)}`}>
                          {preset.tag}
                        </span>
                        <span className="font-mono text-[9px] text-slate-400 truncate max-w-[90px]">
                          {preset.command.split('/').pop()}
                        </span>
                      </div>
                      <h4 className="text-xs font-bold text-slate-900 dark:text-slate-100 line-clamp-1 mb-0.5">
                        {preset.title}
                      </h4>
                      <p className="text-[10px] text-slate-500 dark:text-slate-400 line-clamp-2 leading-relaxed mb-2">
                        {preset.description}
                      </p>
                    </div>
                    <div className="flex items-center gap-1.5 pt-1.5 border-t border-slate-100 dark:border-slate-800">
                      <button
                        type="button"
                        onClick={() => onApplyPreset(preset)}
                        className="flex-1 text-[11px] font-semibold py-1 px-2 rounded-lg bg-blue-600 hover:bg-blue-500 text-white cursor-pointer"
                      >
                        载入数据
                      </button>
                      <button
                        type="button"
                        onClick={() =>
                          downloadWithAuth(
                            `/api/batch/presets/${preset.id}/csv`,
                            preset.filename
                          ).catch((error) => onNotifyError(error.message || '下载失败'))
                        }
                        className="text-[11px] font-medium py-1 px-2 rounded-lg bg-slate-100 hover:bg-slate-200 dark:bg-slate-800 text-slate-600 dark:text-slate-300 flex items-center gap-1 cursor-pointer shrink-0"
                      >
                        <Download className="h-3 w-3" />
                        <span>模板</span>
                      </button>
                    </div>
                  </div>
                )
              })}
            </div>
          )}
        </div>
      )}
    </div>
  )
}
