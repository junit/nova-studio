import React from 'react'
import {
  CheckCircle2,
  ChevronRight,
  Code,
  FileText,
  Info,
  RotateCcw,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { JsonCodeEditor } from '@/components/common/JsonCodeEditor'
import { ApiDocsViewer } from '@/components/panels/ApiDocsViewer'
import { PartitionedRequestEditor } from '@/components/panels/PartitionedRequestEditor'
import { SchemaTreeForm } from '@/components/panels/SchemaTreeForm'
import { AssertionsEditor } from '@/components/panels/workbench/AssertionsEditor'
import {
  ParamGridRow,
  ParamGridTable,
  ParamTypePill,
} from '@/components/panels/workbench/ParamGridTable'
import type {
  ApiField,
  ApiMeta,
  CloudService,
  WorkbenchRequestTab,
} from '@/stores/apiStore'
import type {
  OpenApiRequestDraft,
  ProtocolCapabilities,
} from '@/lib/workbench-protocol'
import type { AssertionRule } from '@/lib/workbench-assertions'
import type {
  ProtocolParamRow,
  ProtocolParamsNotice,
  ProtocolUiAdapter,
} from '@/lib/protocol-ui-adapters'

export interface WorkbenchRequestPaneProps {
  activeApi: ApiMeta
  activeService: CloudService | null
  requestTab: WorkbenchRequestTab
  bodyMode: 'form' | 'json'
  formData: Record<string, any>
  bodyFormFields: ApiField[]
  jsonText: string
  jsonError: string | null
  usesPartitionedEditor: boolean
  isAdhocTab: boolean
  protocolCaps: ProtocolCapabilities
  adapter: ProtocolUiAdapter
  effectiveRequestDraft: OpenApiRequestDraft | null
  activeEnvAuthType?: string
  paramsCount: number
  headersCount: number
  cookiesCount: number
  assertions: AssertionRule[]
  autoQueryParams: ProtocolParamRow[]
  autoHeaders: ProtocolParamRow[]
  paramsEmptyNotice: ProtocolParamsNotice | null
  onSetRequestTab: (tab: WorkbenchRequestTab) => void
  onSetBodyMode: (mode: 'form' | 'json') => void
  onRequestDraftChange: (draft: OpenApiRequestDraft) => void
  onTreeFormChange: (next: any) => void
  onJsonChange: (text: string) => void
  onAssertionsChange: (rules: AssertionRule[]) => void
  onReset: () => void
  onApplyDocExample: (ex: any) => void
  onExpandDocs: () => void
}

export const WorkbenchRequestPane: React.FC<WorkbenchRequestPaneProps> = ({
  activeApi,
  activeService,
  requestTab,
  bodyMode,
  formData,
  bodyFormFields,
  jsonText,
  jsonError,
  usesPartitionedEditor,
  isAdhocTab,
  protocolCaps,
  adapter,
  effectiveRequestDraft,
  activeEnvAuthType,
  paramsCount,
  headersCount,
  cookiesCount,
  assertions,
  autoQueryParams,
  autoHeaders,
  paramsEmptyNotice,
  onSetRequestTab,
  onSetBodyMode,
  onRequestDraftChange,
  onTreeFormChange,
  onJsonChange,
  onAssertionsChange,
  onReset,
  onApplyDocExample,
  onExpandDocs,
}) => {
  const enabledAssertionsCount = assertions.filter((r) => r.enabled).length

  return (
    <div className="flex h-full flex-col bg-white dark:bg-slate-900 overflow-hidden">
      {/* Request Tabs Header */}
      <div className="flex flex-wrap items-center justify-between border-b border-slate-200 dark:border-slate-800 bg-slate-50/60 dark:bg-slate-950/50 px-2 sm:px-4 gap-y-1 shrink-0">
        <div className="flex items-center gap-1 -mb-px overflow-x-auto scrollbar-none py-0.5">
          <button
            type="button"
            onClick={() => onSetRequestTab('params')}
            className={`flex items-center gap-1.5 px-2.5 sm:px-3 py-2 text-xs font-semibold border-b-2 transition-all cursor-pointer shrink-0 whitespace-nowrap ${
              requestTab === 'params'
                ? 'border-blue-500 text-blue-600 dark:text-blue-400 bg-white dark:bg-slate-900 font-bold'
                : 'border-transparent text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
            }`}
          >
            <span>Params</span>
            <span className="font-mono text-[10px] text-slate-400 dark:text-slate-500 bg-slate-200/60 dark:bg-slate-800 px-1 rounded-full">
              {paramsCount}
            </span>
          </button>

          <button
            type="button"
            onClick={() => onSetRequestTab('body')}
            className={`flex items-center gap-1.5 px-2.5 sm:px-3 py-2 text-xs font-semibold border-b-2 transition-all cursor-pointer shrink-0 whitespace-nowrap ${
              requestTab === 'body'
                ? 'border-blue-500 text-blue-600 dark:text-blue-400 bg-white dark:bg-slate-900 font-bold'
                : 'border-transparent text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
            }`}
          >
            <span>Body</span>
            <span
              className={`font-mono text-[10px] px-1 rounded font-semibold ${
                usesPartitionedEditor && effectiveRequestDraft?.bodyMode === 'none'
                  ? 'text-slate-500 dark:text-slate-400 bg-slate-200/70 dark:bg-slate-800'
                  : 'text-emerald-600 dark:text-emerald-400 bg-emerald-50 dark:bg-emerald-950/60'
              }`}
            >
              {usesPartitionedEditor ? effectiveRequestDraft?.bodyMode || 'none' : 'json'}
            </span>
          </button>

          <button
            type="button"
            onClick={() => onSetRequestTab('headers')}
            className={`flex items-center gap-1.5 px-2.5 sm:px-3 py-2 text-xs font-semibold border-b-2 transition-all cursor-pointer shrink-0 whitespace-nowrap ${
              requestTab === 'headers'
                ? 'border-blue-500 text-blue-600 dark:text-blue-400 bg-white dark:bg-slate-900 font-bold'
                : 'border-transparent text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
            }`}
          >
            <span>Headers</span>
            <span className="font-mono text-[10px] px-1 rounded-full text-emerald-700 dark:text-emerald-300 bg-emerald-100 dark:bg-emerald-950/60 font-semibold">
              {headersCount}
            </span>
          </button>

          {protocolCaps.supports_cookies && (
            <button
              type="button"
              onClick={() => onSetRequestTab('cookies')}
              className={`flex items-center gap-1.5 px-2.5 sm:px-3 py-2 text-xs font-semibold border-b-2 transition-all cursor-pointer shrink-0 whitespace-nowrap ${
                requestTab === 'cookies'
                  ? 'border-blue-500 text-blue-600 dark:text-blue-400 bg-white dark:bg-slate-900 font-bold'
                  : 'border-transparent text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
              }`}
            >
              <span>Cookies</span>
              {cookiesCount > 0 && (
                <span className="font-mono text-[10px] px-1 rounded-full text-blue-600 dark:text-blue-400 bg-blue-50 dark:bg-blue-950/60 font-semibold">
                  {cookiesCount}
                </span>
              )}
            </button>
          )}

          {protocolCaps.supports_auth_override && (
            <button
              type="button"
              onClick={() => onSetRequestTab('auth')}
              className={`flex items-center gap-1.5 px-2.5 sm:px-3 py-2 text-xs font-semibold border-b-2 transition-all cursor-pointer shrink-0 whitespace-nowrap ${
                requestTab === 'auth'
                  ? 'border-blue-500 text-blue-600 dark:text-blue-400 bg-white dark:bg-slate-900 font-bold'
                  : 'border-transparent text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
              }`}
            >
              <span>Auth</span>
              {effectiveRequestDraft?.auth.mode && effectiveRequestDraft.auth.mode !== 'inherit' ? (
                <span className="font-mono text-[9px] px-1 rounded bg-amber-100 text-amber-700 dark:bg-amber-950/70 dark:text-amber-300 font-semibold">
                  {effectiveRequestDraft.auth.mode}
                </span>
              ) : activeEnvAuthType && activeEnvAuthType !== 'none' ? (
                <span className="h-1.5 w-1.5 rounded-full bg-emerald-500" />
              ) : null}
            </button>
          )}

          <button
            type="button"
            onClick={() => onSetRequestTab('assertions')}
            className={`flex items-center gap-1.5 px-2.5 sm:px-3 py-2 text-xs font-semibold border-b-2 transition-all cursor-pointer shrink-0 whitespace-nowrap ${
              requestTab === 'assertions'
                ? 'border-blue-500 text-blue-600 dark:text-blue-400 bg-white dark:bg-slate-900 font-bold'
                : 'border-transparent text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
            }`}
          >
            <CheckCircle2 className="h-3 w-3" />
            <span>断言</span>
            {enabledAssertionsCount > 0 && (
              <span className="font-mono text-[10px] px-1 rounded-full text-emerald-700 dark:text-emerald-300 bg-emerald-50 dark:bg-emerald-950/60 font-semibold">
                {enabledAssertionsCount}
              </span>
            )}
          </button>

          {!isAdhocTab && (
            <button
              type="button"
              onClick={() => onSetRequestTab('docs')}
              className={`flex items-center gap-1.5 px-2.5 sm:px-3 py-2 text-xs font-semibold border-b-2 transition-all cursor-pointer shrink-0 whitespace-nowrap ${
                requestTab === 'docs'
                  ? 'border-blue-500 text-blue-600 dark:text-blue-400 bg-white dark:bg-slate-900 font-bold'
                  : 'border-transparent text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
              }`}
            >
              <Info className="h-3 w-3" />
              <span>接口文档</span>
            </button>
          )}
        </div>

        {usesPartitionedEditor &&
          requestTab !== 'docs' &&
          requestTab !== 'body' &&
          requestTab !== 'assertions' && (
            <div className="flex items-center gap-2 py-1">
              <Button
                variant="ghost"
                size="sm"
                onClick={onReset}
                className="h-6 px-2 text-[11px] text-slate-500 dark:text-slate-400 hover:text-slate-800 dark:hover:text-slate-200 cursor-pointer"
                title="重置为默认/示例参数"
              >
                <RotateCcw className="h-2.5 w-2.5 mr-1" />
                <span>重置</span>
              </Button>
            </div>
          )}

        {!usesPartitionedEditor && requestTab === 'body' && (
          <div className="flex items-center gap-2 py-1">
            <div className="flex items-center rounded-lg bg-slate-200/70 dark:bg-slate-800 p-0.5 text-xs font-medium">
              <button
                type="button"
                onClick={() => onSetBodyMode('form')}
                className={`flex items-center gap-1 px-2.5 py-0.5 rounded-md text-[11px] font-semibold transition-all cursor-pointer ${
                  bodyMode === 'form'
                    ? 'bg-white dark:bg-slate-700 text-slate-900 dark:text-slate-100 shadow-2xs'
                    : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
                }`}
              >
                <FileText className="h-3 w-3" />
                <span>表单模式</span>
              </button>
              <button
                type="button"
                onClick={() => onSetBodyMode('json')}
                className={`flex items-center gap-1 px-2.5 py-0.5 rounded-md text-[11px] font-semibold transition-all cursor-pointer ${
                  bodyMode === 'json'
                    ? 'bg-white dark:bg-slate-700 text-slate-900 dark:text-slate-100 shadow-2xs'
                    : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
                }`}
              >
                <Code className="h-3 w-3" />
                <span>JSON (Raw)</span>
              </button>
            </div>

            <Button
              variant="ghost"
              size="sm"
              onClick={onReset}
              className="h-6 px-2 text-[11px] text-slate-500 dark:text-slate-400 hover:text-slate-800 dark:hover:text-slate-200 cursor-pointer"
              title="重置为官方示例参数"
            >
              <RotateCcw className="h-2.5 w-2.5 mr-1" />
              <span>重置</span>
            </Button>
          </div>
        )}
      </div>

      {/* Request Tab Contents */}
      <div className="flex-1 overflow-y-auto p-4">
        {usesPartitionedEditor &&
          effectiveRequestDraft &&
          requestTab !== 'docs' &&
          requestTab !== 'assertions' && (
            <PartitionedRequestEditor
              api={activeApi}
              service={activeService}
              activeTab={requestTab}
              draft={effectiveRequestDraft}
              onChange={onRequestDraftChange}
              onReset={onReset}
              onSwitchTab={(tab) => onSetRequestTab(tab)}
            />
          )}

        {requestTab === 'assertions' && (
          <AssertionsEditor rules={assertions} onChange={onAssertionsChange} />
        )}

        {/* 非分区协议（如腾讯云 IM / API 3.0）Params：由 ProtocolUiAdapter 驱动 */}
        {!usesPartitionedEditor && requestTab === 'params' && (
          <div className="space-y-3">
            {paramsEmptyNotice ? (
              <div className="rounded-xl border border-blue-200/80 dark:border-blue-900/50 bg-blue-50/40 dark:bg-blue-950/20 p-4 space-y-3">
                <div className="flex items-start gap-3">
                  <div className="p-1.5 rounded-lg bg-blue-100 dark:bg-blue-900/60 text-blue-600 dark:text-blue-400 mt-0.5 shrink-0">
                    <Info className="h-4 w-4" />
                  </div>
                  <div className="space-y-1.5 flex-1 min-w-0">
                    <h4 className="text-xs font-semibold text-slate-800 dark:text-slate-200 flex items-center gap-2">
                      <span>{paramsEmptyNotice.title}</span>
                      {paramsEmptyNotice.badge && (
                        <span className="font-mono text-[10px] px-1.5 py-0.2 rounded bg-blue-100 dark:bg-blue-900/60 text-blue-700 dark:text-blue-300 font-normal">
                          {paramsEmptyNotice.badge}
                        </span>
                      )}
                    </h4>
                    <p className="text-xs text-slate-600 dark:text-slate-400 leading-relaxed">
                      {paramsEmptyNotice.summary}
                    </p>
                    <ul className="text-xs text-slate-600 dark:text-slate-400 space-y-1 list-disc list-inside">
                      {paramsEmptyNotice.bullets.map((line, i) => (
                        <li key={i}>{line}</li>
                      ))}
                    </ul>
                    {paramsEmptyNotice.footnote && (
                      <p className="text-[11px] text-slate-400 dark:text-slate-500 pt-0.5">
                        {paramsEmptyNotice.footnote}
                      </p>
                    )}
                  </div>
                </div>
                {paramsEmptyNotice.ctaLabel && paramsEmptyNotice.ctaTab && (
                  <div className="pt-2 border-t border-blue-200/50 dark:border-blue-900/30 flex items-center justify-end">
                    <button
                      type="button"
                      onClick={() => onSetRequestTab(paramsEmptyNotice.ctaTab!)}
                      className="inline-flex items-center gap-1 text-xs font-semibold text-blue-600 dark:text-blue-400 hover:text-blue-700 cursor-pointer"
                    >
                      <span>
                        {paramsEmptyNotice.ctaLabel} ({headersCount} 项)
                      </span>
                      <ChevronRight className="h-3.5 w-3.5" />
                    </button>
                  </div>
                )}
              </div>
            ) : (
              <>
                <p className="text-[11px] text-slate-400 dark:text-slate-500">
                  以下 Query 参数将在发包时由服务端根据环境配置自动注入：
                </p>
                <ParamGridTable subtle>
                  {autoQueryParams.map((p) => (
                    <ParamGridRow
                      key={p.key}
                      enabledSlot={
                        <input
                          type="checkbox"
                          checked
                          readOnly
                          disabled
                          className="rounded border-slate-300 dark:border-slate-600 opacity-70 cursor-not-allowed"
                        />
                      }
                      nameSlot={
                        <span className="font-mono font-semibold text-slate-800 dark:text-slate-200 truncate">
                          {p.key}
                        </span>
                      }
                      typeSlot={<ParamTypePill type={p.type || 'string'} />}
                      valueSlot={
                        <span
                          className="block font-mono text-blue-600 dark:text-blue-400 truncate px-1 font-medium"
                          title={p.value}
                        >
                          {p.value}
                        </span>
                      }
                      descSlot={
                        <span className="truncate" title={p.desc}>
                          {p.desc}
                        </span>
                      }
                      actionSlot={
                        <span className="text-[10px] text-slate-400 dark:text-slate-500 select-none">
                          自动
                        </span>
                      }
                    />
                  ))}
                </ParamGridTable>
              </>
            )}
          </div>
        )}

        {/* 非分区协议 Body：统一 SchemaTreeForm，字段快捷动作由 ProtocolUiAdapter 提供 */}
        {!usesPartitionedEditor && requestTab === 'body' && (
          <div>
            {bodyMode === 'form' ? (
              <SchemaTreeForm
                value={formData}
                fields={bodyFormFields}
                rootType="object"
                resetKey={activeApi.api_id || ''}
                onChange={onTreeFormChange}
                renderFieldActions={({ field, value: curList, onChange: updateNode }) => {
                  const actions = adapter.getFieldQuickActions(field)
                  if (actions.length === 0) return null
                  const arr = Array.isArray(curList) ? curList : []
                  return (
                    <div className="inline-flex items-center gap-1">
                      {actions.map((act) => (
                        <button
                          key={act.id}
                          type="button"
                          onClick={() => updateNode([...arr, structuredClone(act.sampleItem)])}
                          className="px-1.5 py-0.5 rounded text-[10px] font-medium bg-slate-100 dark:bg-slate-800 text-slate-600 dark:text-slate-300 hover:bg-slate-200 dark:hover:bg-slate-700 cursor-pointer"
                        >
                          {act.label}
                        </button>
                      ))}
                    </div>
                  )
                }}
              />
            ) : (
              <JsonCodeEditor
                value={jsonText}
                onChange={onJsonChange}
                error={jsonError}
                height="260px"
                minHeight="180px"
                placeholder="请输入请求 JSON 报文..."
                label="请求包体 (JSON RAW)"
                showLineNumbers={true}
              />
            )}
          </div>
        )}

        {/* 非分区协议 Headers：由 ProtocolUiAdapter 驱动 */}
        {!usesPartitionedEditor && requestTab === 'headers' && (
          <div className="space-y-3">
            <p className="text-[11px] text-slate-500 dark:text-slate-400">
              以下请求头在发包时由协议驱动与签名引擎自动组装：
            </p>
            <ParamGridTable subtle>
              {autoHeaders.map((h) => (
                <ParamGridRow
                  key={h.key}
                  enabledSlot={
                    <input
                      type="checkbox"
                      checked
                      readOnly
                      disabled
                      className="rounded border-slate-300 dark:border-slate-600 opacity-70 cursor-not-allowed"
                    />
                  }
                  nameSlot={
                    <span className="font-mono font-semibold text-slate-800 dark:text-slate-200 truncate">
                      {h.key}
                      {h.required && <span className="text-rose-500 ml-0.5 font-bold">*</span>}
                    </span>
                  }
                  typeSlot={<ParamTypePill type={h.type || 'string'} />}
                  valueSlot={
                    <span
                      className="block font-mono text-blue-600 dark:text-blue-400 truncate px-1 font-medium"
                      title={h.value}
                    >
                      {h.value}
                    </span>
                  }
                  descSlot={
                    <span className="truncate" title={h.desc}>
                      {h.desc}
                    </span>
                  }
                  actionSlot={
                    <span className="text-[10px] text-slate-400 dark:text-slate-500 select-none">
                      自动
                    </span>
                  }
                />
              ))}
            </ParamGridTable>
          </div>
        )}

        {requestTab === 'docs' && (
          <ApiDocsViewer
            api={activeApi}
            onApplyExample={onApplyDocExample}
            onToggleExpand={onExpandDocs}
          />
        )}
      </div>
    </div>
  )
}
