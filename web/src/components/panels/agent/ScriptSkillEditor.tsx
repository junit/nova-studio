import { useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import {
  Braces,
  CheckCircle2,
  Code2,
  Download,
  FileUp,
  History,
  Loader2,
  Play,
  RotateCcw,
  ShieldAlert,
  ShieldCheck,
  Sparkles,
  Wand2,
  X,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { CodeEditor } from '@/components/common/CodeEditor'
import { ConfirmationDialog } from '@/components/common/ConfirmationDialog'
import { dialogStyles } from '@/components/common/dialogStyles'
import { getAccessToken } from '@/lib/auth'
import { formatExtensionErrorDetail } from '../extensions/types'
import {
  buildDefaultDebugArgs,
  buildExampleSchema,
  deriveSkillNameFromFilename,
  formatJsonSchemaText,
  inferSchemaFromPythonCode,
  SCRIPT_SKILL_BUILTINS,
  SCRIPT_SKILL_TEMPLATES,
  validateScriptSkillName,
  type ScriptSkillTemplate,
} from '@/lib/script-skill-helpers'
import {
  SkillSecurityReportView,
  type ScriptSkillDraft,
  type SkillSecurityScanReport,
} from './SkillSecurityReportView'
import type { ScriptSkillItem } from './drawer/types'

const inputClass =
  'w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500 disabled:opacity-60 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100'

type EditorPage = 'editor' | 'security' | 'debug' | 'versions'

type ConfirmationState = {
  title: string
  description: string
  confirmLabel: string
  destructive?: boolean
  action: () => void
}

type VersionEntry = {
  revision: number
  created_at?: string
  description?: string
}

type VersionDetail = {
  code: string
  description: string
  revision: number
  input_schema?: unknown
  schema_format?: ScriptSkillItem['schema_format']
}

interface ScriptSkillEditorProps {
  botId: string
  skill?: ScriptSkillItem | null
  initialDraft?: ScriptSkillDraft | null
  initialSecurityScan?: SkillSecurityScanReport | null
  initialAstError?: string | null
  onSaved: () => void | Promise<void>
  onClose: () => void
}

export function ScriptSkillEditor({
  botId,
  skill,
  initialDraft,
  initialSecurityScan = null,
  initialAstError = null,
  onSaved,
  onClose,
}: ScriptSkillEditorProps) {
  const defaultCode = 'def execute(**kwargs):\n    return kwargs\n'
  const initialName = skill?.name || initialDraft?.name || ''
  const initialDesc = skill?.description || initialDraft?.description || ''
  const initialCode = skill?.code || initialDraft?.python_code || defaultCode
  const initialFormat: ScriptSkillItem['schema_format'] =
    skill?.schema_format || initialDraft?.schema_format || 'description-map'
  const initialSchemaText = JSON.stringify(skill?.input_schema || initialDraft?.input_schema || {}, null, 2)

  const [page, setPage] = useState<EditorPage>('editor')
  const [name, setName] = useState(initialName)
  const [description, setDescription] = useState(initialDesc)
  const [code, setCode] = useState(initialCode)
  const [format, setFormat] = useState<ScriptSkillItem['schema_format']>(initialFormat)
  const [schema, setSchema] = useState(initialSchemaText)
  const [revision, setRevision] = useState(skill?.revision || 0)
  const [reloadSeq, setReloadSeq] = useState(0)
  const [loading, setLoading] = useState(Boolean(skill))
  const [ready, setReady] = useState(!skill)
  const [busy, setBusy] = useState(false)
  const [scanning, setScanning] = useState(false)
  const [scanReport, setScanReport] = useState<SkillSecurityScanReport | null>(initialSecurityScan)
  const [astError, setAstError] = useState<string | null>(initialAstError)
  const [scanError, setScanError] = useState('')
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [confirmState, setConfirmState] = useState<ConfirmationState | null>(null)

  // Lazy version-history state (loaded only when user selects the versions tab).
  const [versions, setVersions] = useState<VersionEntry[]>([])
  const [versionsLoading, setVersionsLoading] = useState(false)
  const [versionsError, setVersionsError] = useState('')
  const [selectedVer, setSelectedVer] = useState(0)
  const [versionDetail, setVersionDetail] = useState<VersionDetail | null>(null)
  const [versionDetailLoading, setVersionDetailLoading] = useState(false)
  const [rollingBack, setRollingBack] = useState(false)
  const [versionsSeq, setVersionsSeq] = useState(0)

  const baselineRef = useRef({
    name: initialName,
    description: initialDesc,
    code: initialCode,
    format: initialFormat,
    schema: initialSchemaText,
  })
  const identity = useRef(getAccessToken())
  const alive = useRef(true)
  const saving = useRef(false)
  const dialog = useRef<HTMLDialogElement>(null)
  const titleRef = useRef<HTMLHeadingElement>(null)

  const dirty =
    ready &&
    (name !== baselineRef.current.name ||
      description !== baselineRef.current.description ||
      code !== baselineRef.current.code ||
      format !== baselineRef.current.format ||
      schema !== baselineRef.current.schema)

  const nameValidation = name.trim() ? validateScriptSkillName(name.trim()) : { valid: true, reason: '' }

  useEffect(() => {
    const previous = document.activeElement as HTMLElement | null
    dialog.current?.showModal()
    titleRef.current?.focus()
    return () => {
      dialog.current?.close()
      if (previous?.isConnected) previous.focus()
    }
  }, [])

  useEffect(() => {
    alive.current = true
    const controller = new AbortController()
    const timer = setTimeout(() => controller.abort(), 15000)
    if (skill) {
      setLoading(true)
      setError('')
      void fetch(`/api/agent/bots/${encodeURIComponent(botId)}/script-skills/${encodeURIComponent(skill.name)}`, {
        signal: controller.signal,
      })
        .then(async (response) => {
          const value = await response.json()
          if (!response.ok) throw new Error(typeof value.detail === 'string' ? value.detail : '无法读取脚本技能')
          if (alive.current && identity.current === getAccessToken()) {
            const current = value.skill as ScriptSkillItem
            const loadedSchema = JSON.stringify(current.input_schema || {}, null, 2)
            setReady(true)
            setCode(current.code)
            setDescription(current.description)
            setRevision(current.revision)
            setFormat(current.schema_format)
            setSchema(loadedSchema)
            baselineRef.current = {
              name: current.name,
              description: current.description,
              code: current.code,
              format: current.schema_format,
              schema: loadedSchema,
            }
          }
        })
        .catch((cause) => {
          if (alive.current) setError(cause.message || '读取失败，请重新打开')
        })
        .finally(() => {
          clearTimeout(timer)
          if (alive.current) setLoading(false)
        })
    }
    return () => {
      alive.current = false
      controller.abort()
      clearTimeout(timer)
    }
  }, [botId, skill?.name, reloadSeq])

  // Fetch version history ONLY when the user explicitly opens the versions tab.
  useEffect(() => {
    if (!skill || page !== 'versions') return
    const controller = new AbortController()
    const timer = setTimeout(() => controller.abort(), 10000)
    setVersionsLoading(true)
    setVersionsError('')
    void fetch(
      `/api/agent/bots/${encodeURIComponent(botId)}/script-skills/${encodeURIComponent(skill.name)}/versions`,
      { signal: controller.signal },
    )
      .then(async (response) => {
        const value = await response.json()
        if (!response.ok) throw new Error(typeof value.detail === 'string' ? value.detail : '无法读取版本列表')
        const nextVersions: VersionEntry[] = Array.isArray(value.versions)
          ? value.versions.filter((item: any) => Number.isInteger(item?.revision) && item.revision > 0)
          : []
        if (alive.current && identity.current === getAccessToken()) {
          setVersions(nextVersions)
          setSelectedVer((prev) =>
            prev && nextVersions.some((item) => item.revision === prev) ? prev : nextVersions[0]?.revision || 0,
          )
        }
      })
      .catch((cause) => {
        if (alive.current && !controller.signal.aborted) {
          setVersionsError(cause instanceof Error ? cause.message : '无法读取版本列表')
        }
      })
      .finally(() => {
        clearTimeout(timer)
        if (alive.current) setVersionsLoading(false)
      })
    return () => {
      controller.abort()
      clearTimeout(timer)
    }
  }, [botId, skill?.name, page, versionsSeq])

  useEffect(() => {
    if (!skill || page !== 'versions' || !selectedVer) return
    const controller = new AbortController()
    const timer = setTimeout(() => controller.abort(), 10000)
    setVersionDetail(null)
    setVersionDetailLoading(true)
    void fetch(
      `/api/agent/bots/${encodeURIComponent(botId)}/script-skills/${encodeURIComponent(skill.name)}/versions/${selectedVer}`,
      { signal: controller.signal },
    )
      .then(async (response) => {
        const value = await response.json()
        if (!response.ok) throw new Error(typeof value.detail === 'string' ? value.detail : '无法读取该版本源码')
        if (alive.current && identity.current === getAccessToken()) {
          setVersionDetail(value.skill as VersionDetail)
        }
      })
      .catch((cause) => {
        if (alive.current && !controller.signal.aborted) {
          setVersionsError(cause instanceof Error ? cause.message : '读取版本源码失败')
        }
      })
      .finally(() => {
        clearTimeout(timer)
        if (alive.current) setVersionDetailLoading(false)
      })
    return () => {
      controller.abort()
      clearTimeout(timer)
    }
  }, [botId, skill?.name, page, selectedVer])

  function requestClose() {
    if (busy || rollingBack) return
    if (dirty) {
      setConfirmState({
        title: '放弃未保存的更改？',
        description: '当前脚本代码或参数契约尚未保存，关闭后修改将会丢失。',
        confirmLabel: '放弃并关闭',
        destructive: true,
        action: () => onClose(),
      })
      return
    }
    onClose()
  }

  function applyTemplate(tpl: ScriptSkillTemplate) {
    const schemaObj = format === 'json-schema-2020-12' ? tpl.jsonSchema : tpl.descriptionMap
    const doApply = () => {
      setCode(tpl.pythonCode)
      setSchema(JSON.stringify(schemaObj, null, 2))
      if (!description.trim()) setDescription(tpl.description)
      setScanReport(null)
      setAstError(null)
      setScanError('')
      setError('')
      setNotice(`已套用「${tpl.label}」模板与对应参数契约`)
    }
    if (code !== defaultCode && code.trim() && code !== tpl.pythonCode) {
      setConfirmState({
        title: `套用「${tpl.label}」模板？`,
        description: '当前编辑器中已有脚本代码，套用模板会覆盖脚本代码与入参契约内容。',
        confirmLabel: '确认覆盖套用',
        action: doApply,
      })
      return
    }
    doApply()
  }

  function handleImportFile(file: File | undefined) {
    if (!file) return
    if (file.size > 256 * 1024) {
      setError('导入脚本大小不能超过 256 KiB')
      return
    }
    void file
      .text()
      .then((text) => {
        if (!alive.current || identity.current !== getAccessToken()) return
        setCode(text)
        setScanReport(null)
        setAstError(null)
        setScanError('')
        setError('')
        if (!skill && !name.trim()) {
          const derived = deriveSkillNameFromFilename(file.name)
          if (derived) setName(derived)
        }
        setNotice(`已导入 ${file.name}`)
      })
      .catch(() => {
        if (alive.current) setError('读取脚本文件失败')
      })
  }

  function handleExportFile() {
    if (typeof Blob === 'undefined' || typeof URL === 'undefined' || typeof URL.createObjectURL !== 'function') return
    const filename = `${(name.trim() || 'script_skill').replace(/[^A-Za-z0-9_.-]+/g, '_')}.py`
    const blob = new Blob([code], { type: 'text/x-python;charset=utf-8' })
    const url = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = filename
    document.body.appendChild(link)
    link.click()
    link.remove()
    URL.revokeObjectURL(url)
    setNotice(`已导出 ${filename}`)
  }

  function handleInferSchema() {
    const inferred = inferSchemaFromPythonCode(code, format)
    setSchema(JSON.stringify(inferred.schema, null, 2))
    setError('')
    setNotice(
      inferred.paramsCount > 0
        ? `已从 def execute(...) 提取 ${inferred.paramsCount} 个参数并更新契约`
        : '未在 def execute(...) 中识别到具名参数（可使用 **kwargs 或手动编辑 JSON）',
    )
  }

  function handleInsertExampleSchema() {
    setSchema(JSON.stringify(buildExampleSchema(format), null, 2))
    setError('')
    setNotice('已填入推荐入参契约示例')
  }

  function handleFormatSchema() {
    try {
      const formatted = formatJsonSchemaText(schema)
      setSchema(formatted)
      setError('')
      setNotice('已格式化入参契约 JSON')
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '入参契约必须是 JSON 对象')
    }
  }

  async function runDraftSecurityScan(targetCode: string = code) {
    if (!targetCode.trim() || scanning || identity.current !== getAccessToken()) return
    setScanning(true)
    setScanError('')
    setNotice('')
    try {
      const response = await fetch(`/api/agent/bots/${encodeURIComponent(botId)}/script-skills/security-scan-draft`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ python_code: targetCode }),
      })
      const value = await response.json()
      if (!response.ok) throw new Error(typeof value.detail === 'string' ? value.detail : '静态安全扫描失败')
      if (alive.current && identity.current === getAccessToken()) {
        setAstError(typeof value.ast_error === 'string' ? value.ast_error : null)
        setScanReport((value.security_scan || null) as SkillSecurityScanReport | null)
      }
    } catch (cause) {
      if (alive.current && identity.current === getAccessToken()) {
        setScanError(cause instanceof Error ? cause.message : '静态安全扫描失败')
      }
    } finally {
      if (alive.current) setScanning(false)
    }
  }

  async function save() {
    if (saving.current || !ready || loading || identity.current !== getAccessToken()) return
    let contract: unknown
    try {
      contract = JSON.parse(schema)
      if (!contract || typeof contract !== 'object' || Array.isArray(contract)) throw new Error()
    } catch {
      setPage('editor')
      setError('入参契约必须是 JSON 对象')
      return
    }
    const trimmedName = name.trim()
    if (!/^[A-Za-z0-9_]{1,128}$/.test(trimmedName) || !code.trim()) {
      setPage('editor')
      setError('请填写合法英文标识及 Python 代码')
      return
    }
    saving.current = true
    setBusy(true)
    setError('')
    setNotice('')
    try {
      const response = await fetch(`/api/agent/bots/${encodeURIComponent(botId)}/script-skills`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          name: trimmedName,
          description,
          python_code: code,
          schema_format: format,
          input_schema: contract,
          expected_revision: revision,
        }),
      })
      const rawText = await response.text()
      let value: any = null
      if (rawText) {
        try { value = JSON.parse(rawText) } catch { value = null }
      }
      if (!response.ok) {
        if (response.status === 422 || response.status === 400) {
          void runDraftSecurityScan(code)
        }
        throw new Error(
          response.status === 409
            ? '已有其他修改，请关闭并重新打开后合并；当前草稿仍保留在编辑器中。'
            : formatExtensionErrorDetail(value, rawText, response.status),
        )
      }
      if (alive.current && identity.current === getAccessToken()) {
        setName(trimmedName)
        baselineRef.current = {
          name: trimmedName,
          description,
          code,
          format,
          schema,
        }
        await onSaved()
      }
    } catch (cause) {
      if (alive.current && identity.current === getAccessToken()) {
        setError(cause instanceof Error ? cause.message : '保存失败')
      }
    } finally {
      saving.current = false
      if (alive.current) setBusy(false)
    }
  }

  async function handleRollbackToVersion(targetRevision: number, skipDirtyConfirm = false) {
    if (!skill || rollingBack || identity.current !== getAccessToken()) return
    if (dirty && !skipDirtyConfirm) {
      setConfirmState({
        title: `回滚到版本 ${targetRevision}？`,
        description: '当前编辑器有未保存修改，回滚将覆盖本地草稿并发布为新版本。',
        confirmLabel: '确认回滚',
        destructive: true,
        action: () => void handleRollbackToVersion(targetRevision, true),
      })
      return
    }
    const latestRevision = versions[0]?.revision || revision
    setRollingBack(true)
    setVersionsError('')
    try {
      const response = await fetch(
        `/api/agent/bots/${encodeURIComponent(botId)}/script-skills/${encodeURIComponent(skill.name)}/rollback`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ revision: targetRevision, expected_revision: latestRevision }),
        },
      )
      const rawText = await response.text()
      let value: any = null
      if (rawText) {
        try { value = JSON.parse(rawText) } catch { value = null }
      }
      if (!response.ok) throw new Error(formatExtensionErrorDetail(value, rawText, response.status))
      if (alive.current && identity.current === getAccessToken()) {
        setReloadSeq((v) => v + 1)
        setVersionsSeq((v) => v + 1)
        setNotice(`已回滚至历史版本 ${targetRevision} 并发布为新版本`)
        await onSaved()
      }
    } catch (cause) {
      if (alive.current && identity.current === getAccessToken()) {
        setVersionsError(cause instanceof Error ? cause.message : '版本回滚失败')
      }
    } finally {
      if (alive.current) setRollingBack(false)
    }
  }

  const navPages: Array<{ id: EditorPage; label: string }> = [
    { id: 'editor', label: '脚本与契约' },
    { id: 'security', label: '安全与预检' },
    { id: 'debug', label: '参数调试' },
    ...(skill ? [{ id: 'versions' as const, label: '版本历史' }] : []),
  ]

  const isHistoricalSelected = Boolean(
    skill && selectedVer > 0 && versions.length > 0 && selectedVer !== versions[0].revision,
  )

  return createPortal(
    <>
      <dialog
        ref={dialog}
        aria-label={skill ? '编辑脚本技能' : '新建脚本技能'}
        onCancel={(event) => {
          event.preventDefault()
          requestClose()
        }}
        onClick={(event) => {
          if (event.target === dialog.current) requestClose()
        }}
        className={dialogStyles.shell}
      >
        <div className="flex h-full min-h-0 flex-col">
          <header className={dialogStyles.header}>
            <div className="min-w-0">
              <div className="flex flex-wrap items-center gap-2">
                <h2 ref={titleRef} tabIndex={-1} className={dialogStyles.title}>
                  {skill
                    ? `编辑脚本技能 · 版本 ${revision}`
                    : initialDraft
                      ? '从排障会话沉淀脚本技能草案'
                      : '新建脚本技能'}
                </h2>
                {dirty && (
                  <span className="inline-flex items-center rounded-full border border-amber-200 bg-amber-50 px-2 py-0.5 text-[11px] font-medium text-amber-700 dark:border-amber-800/80 dark:bg-amber-950/60 dark:text-amber-300">
                    未保存
                  </span>
                )}
              </div>
              <p className={dialogStyles.subtitle}>
                脚本保存到当前智能体的个人空间；保存前自动执行 AST 预检与静态安全扫描
              </p>
            </div>
            <button
              type="button"
              aria-label="关闭脚本技能编辑器"
              disabled={busy || rollingBack}
              onClick={requestClose}
              className={dialogStyles.close}
            >
              <X className="h-5 w-5" />
            </button>
          </header>

          <div className="flex min-h-0 flex-1 flex-col sm:flex-row">
            <nav
              aria-label="脚本技能编辑分区"
              className="shrink-0 border-b border-slate-200 px-3 dark:border-slate-800 sm:w-44 sm:border-b-0 sm:border-r sm:px-3 sm:py-5"
            >
              <div
                role="tablist"
                aria-label="脚本技能编辑分类"
                className="flex overflow-x-auto sm:flex-col"
                onKeyDown={(event) => {
                  const offset = ['ArrowRight', 'ArrowDown'].includes(event.key)
                    ? 1
                    : ['ArrowLeft', 'ArrowUp'].includes(event.key)
                      ? -1
                      : 0
                  if (!offset && event.key !== 'Home' && event.key !== 'End') return
                  event.preventDefault()
                  const index = navPages.findIndex((item) => item.id === page)
                  const next =
                    event.key === 'Home'
                      ? 0
                      : event.key === 'End'
                        ? navPages.length - 1
                        : (index + offset + navPages.length) % navPages.length
                  setPage(navPages[next].id)
                  event.currentTarget
                    .querySelector<HTMLButtonElement>(`#skill-editor-tab-${navPages[next].id}`)
                    ?.focus()
                }}
              >
                {navPages.map((item) => {
                  const active = page === item.id
                  return (
                    <button
                      key={item.id}
                      type="button"
                      role="tab"
                      id={`skill-editor-tab-${item.id}`}
                      aria-selected={active}
                      aria-controls={`skill-editor-panel-${item.id}`}
                      tabIndex={active ? 0 : -1}
                      onClick={() => setPage(item.id)}
                      className={`flex flex-1 items-center justify-between gap-1.5 whitespace-nowrap border-b-2 px-3 py-3 text-sm font-medium cursor-pointer focus-visible:outline-2 focus-visible:outline-blue-500 sm:flex-none sm:rounded-md sm:border-b-0 sm:text-left ${
                        active
                          ? 'border-blue-600 text-blue-700 sm:bg-slate-100 dark:text-blue-400 dark:sm:bg-slate-800'
                          : 'border-transparent text-slate-600 hover:bg-slate-50 dark:text-slate-400 dark:hover:bg-slate-800'
                      }`}
                    >
                      <span>{item.label}</span>
                      {item.id === 'security' && (astError || scanReport?.verdict === 'dangerous') && (
                        <span className="h-2 w-2 rounded-full bg-red-500 shrink-0" aria-hidden="true" />
                      )}
                      {item.id === 'security' && !astError && scanReport?.verdict === 'caution' && (
                        <span className="h-2 w-2 rounded-full bg-amber-500 shrink-0" aria-hidden="true" />
                      )}
                      {item.id === 'security' && !astError && scanReport?.verdict === 'safe' && (
                        <span className="h-2 w-2 rounded-full bg-emerald-500 shrink-0" aria-hidden="true" />
                      )}
                    </button>
                  )
                })}
              </div>
            </nav>

            <div className={dialogStyles.content}>
              {/* 1. 脚本与契约：默认始终挂载，保证既有选择器与快捷填写链路畅通 */}
              <section
                id="skill-editor-panel-editor"
                role="tabpanel"
                aria-labelledby="skill-editor-tab-editor"
                hidden={page !== 'editor'}
                className="space-y-6"
              >
                <div className="space-y-4">
                  <div>
                    <h3 className="text-base font-semibold">基本信息</h3>
                    <p className="mt-1 text-xs text-slate-500 dark:text-slate-400">
                      清晰的名称、描述与入参格式能让智能体更准确地识别并传入正确参数。
                    </p>
                  </div>

                  <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                    <div>
                      <label htmlFor="script-skill-name" className="mb-1.5 block text-sm font-medium">
                        脚本英文标识
                      </label>
                      <input
                        id="script-skill-name"
                        className={`${inputClass} font-mono`}
                        value={name}
                        disabled={Boolean(skill) || busy || loading}
                        placeholder="如 query_live_streams"
                        onChange={(event) => {
                          setName(event.target.value)
                          if (error) setError('')
                        }}
                      />
                      {!nameValidation.valid && (
                        <p className="mt-1 text-xs text-amber-600 dark:text-amber-400">{nameValidation.reason}</p>
                      )}
                    </div>

                    <div>
                      <label htmlFor="script-skill-format" className="mb-1.5 block text-sm font-medium">
                        入参契约格式
                      </label>
                      <select
                        id="script-skill-format"
                        className={inputClass}
                        value={format}
                        disabled={busy || loading}
                        onChange={(event) => {
                          setFormat(event.target.value as ScriptSkillItem['schema_format'])
                          setNotice('')
                        }}
                      >
                        <option value="description-map">参数说明字典（模型自由理解）</option>
                        <option value="json-schema-2020-12">JSON Schema 2020-12（运行前严格校验）</option>
                      </select>
                    </div>
                  </div>

                  <div>
                    <label htmlFor="script-skill-description" className="mb-1.5 block text-sm font-medium">
                      功能描述
                    </label>
                    <input
                      id="script-skill-description"
                      className={inputClass}
                      value={description}
                      disabled={busy || loading}
                      placeholder="简述该技能的用途、适用场景与返回值含义，帮助智能体精准决策"
                      onChange={(event) => setDescription(event.target.value)}
                    />
                  </div>
                </div>

                {/* Python 脚本区域 */}
                <div className="space-y-2.5 border-t border-slate-200 pt-5 dark:border-slate-800">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex items-center gap-2 min-w-0">
                      <Code2 className="h-4 w-4 text-blue-600 dark:text-blue-400 shrink-0" />
                      <h4 className="text-sm font-semibold">Python 脚本</h4>
                      <span className="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[11px] text-slate-600 dark:bg-slate-800 dark:text-slate-300">
                        {(name.trim() || 'script') + '.py'}
                      </span>
                    </div>
                    <div className="flex flex-wrap items-center gap-1.5">
                      {!skill &&
                        SCRIPT_SKILL_TEMPLATES.map((tpl) => (
                          <Button
                            key={tpl.id}
                            type="button"
                            size="sm"
                            variant="outline"
                            disabled={busy || loading}
                            title={tpl.summary}
                            onClick={() => applyTemplate(tpl)}
                            className="h-7 px-2 text-xs"
                          >
                            <Sparkles className="mr-1 h-3 w-3 text-amber-500" />
                            {tpl.label}
                          </Button>
                        ))}
                      <label
                        className={`inline-flex h-7 items-center gap-1 rounded-md border border-slate-200 bg-white px-2 text-xs font-medium text-slate-700 hover:bg-slate-50 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200 dark:hover:bg-slate-800 ${
                          busy || loading ? 'pointer-events-none opacity-50' : 'cursor-pointer'
                        }`}
                      >
                        <FileUp className="h-3 w-3 text-slate-500" />
                        <span>导入 .py</span>
                        <input
                          type="file"
                          accept=".py,text/x-python,text/plain"
                          className="sr-only"
                          disabled={busy || loading}
                          onChange={(event) => {
                            const file = event.target.files?.[0]
                            handleImportFile(file)
                            event.target.value = ''
                          }}
                        />
                      </label>
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        disabled={busy || loading || !code.trim()}
                        onClick={handleExportFile}
                        className="h-7 px-2 text-xs"
                      >
                        <Download className="mr-1 h-3 w-3 text-slate-500" />
                        <span>导出 .py</span>
                      </Button>
                    </div>
                  </div>

                  <details className="rounded-md border border-slate-200/80 bg-slate-50/70 px-3 py-2 text-xs dark:border-slate-800 dark:bg-slate-950/50">
                    <summary className="cursor-pointer font-medium text-slate-700 dark:text-slate-300">
                      可用内置平台能力速查（脚本内可直接调用，无需额外 import）
                    </summary>
                    <ul className="mt-2 space-y-1.5 text-slate-600 dark:text-slate-400">
                      {SCRIPT_SKILL_BUILTINS.map((item) => (
                        <li key={item.name} className="flex flex-wrap items-baseline gap-x-2">
                          <code className="font-mono text-[11px] font-semibold text-blue-600 dark:text-blue-400">
                            {item.signature}
                          </code>
                          <span>{item.summary}</span>
                        </li>
                      ))}
                    </ul>
                  </details>

                  <div className="overflow-hidden rounded-lg border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-950">
                    <CodeEditor
                      filename={`${name || 'script'}.py`}
                      label="Python 脚本"
                      value={code}
                      onChange={(next) => {
                        setCode(next)
                        setScanReport(null)
                        setAstError(null)
                      }}
                      readOnly={busy || loading}
                      height="18rem"
                    />
                  </div>
                </div>

                {/* 入参契约 JSON 区域 */}
                <div className="space-y-2.5 border-t border-slate-200 pt-5 dark:border-slate-800">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex items-center gap-2 min-w-0">
                      <Braces className="h-4 w-4 text-indigo-600 dark:text-indigo-400 shrink-0" />
                      <h4 className="text-sm font-semibold">入参契约 JSON</h4>
                      <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[11px] text-slate-600 dark:bg-slate-800 dark:text-slate-300">
                        {format === 'json-schema-2020-12' ? '严格校验' : '描述说明'}
                      </span>
                    </div>
                    <div className="flex flex-wrap items-center gap-1.5">
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        aria-label="从脚本推导"
                        disabled={busy || loading}
                        onClick={handleInferSchema}
                        className="h-7 px-2 text-xs"
                        title="解析 def execute(...) 函数签名自动生成入参契约"
                      >
                        <Wand2 className="mr-1 h-3 w-3 text-blue-500" aria-hidden="true" />
                        从脚本推导
                      </Button>
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        disabled={busy || loading}
                        onClick={handleInsertExampleSchema}
                        className="h-7 px-2 text-xs"
                      >
                        插入示例
                      </Button>
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        disabled={busy || loading}
                        onClick={handleFormatSchema}
                        className="h-7 px-2 text-xs"
                      >
                        格式化 JSON
                      </Button>
                    </div>
                  </div>

                  <div className="overflow-hidden rounded-lg border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-950">
                    <CodeEditor
                      filename="input_schema.json"
                      label="入参契约 JSON"
                      value={schema}
                      onChange={setSchema}
                      readOnly={busy || loading}
                      height="10rem"
                    />
                  </div>
                </div>

                {page === 'editor' && (scanReport || astError || scanError || scanning) && (
                  <SkillSecurityReportView
                    report={scanReport}
                    astError={astError}
                    loading={scanning}
                    error={scanError}
                    onRescan={() => void runDraftSecurityScan()}
                    rescanning={scanning}
                  />
                )}
              </section>

              {/* 2. 安全与预检面板 */}
              <section
                id="skill-editor-panel-security"
                role="tabpanel"
                aria-labelledby="skill-editor-tab-security"
                hidden={page !== 'security'}
                className="space-y-4"
              >
                <div className="flex flex-wrap items-start justify-between gap-3">
                  <div>
                    <h3 className="text-base font-semibold">AST 预检与静态安全扫描</h3>
                    <p className="mt-1 text-sm leading-6 text-slate-500 dark:text-slate-400">
                      保存前会校验语法树、`def execute` 入口、禁用模块、高危调用与硬编码凭据风险；标记为危险的脚本将被拦截保存。
                    </p>
                  </div>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    disabled={busy || loading || scanning || !code.trim()}
                    onClick={() => void runDraftSecurityScan()}
                  >
                    {scanning ? (
                      <>
                        <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />
                        扫描中…
                      </>
                    ) : (
                      <>
                        <ShieldCheck className="mr-1.5 h-3.5 w-3.5 text-emerald-600" />
                        立即执行安全扫描
                      </>
                    )}
                  </Button>
                </div>

                {page === 'security' && (scanReport || astError || scanError || scanning) ? (
                  <SkillSecurityReportView
                    report={scanReport}
                    astError={astError}
                    loading={scanning}
                    error={scanError}
                    onRescan={() => void runDraftSecurityScan()}
                    rescanning={scanning}
                  />
                ) : page === 'security' ? (
                  <div className="rounded-lg border border-dashed border-slate-200 px-4 py-8 text-center text-sm text-slate-500 dark:border-slate-800 dark:text-slate-400">
                    <ShieldAlert className="mx-auto mb-2 h-6 w-6 text-slate-400" />
                    <p>尚未对当前脚本草稿执行扫描。</p>
                    <p className="mt-1 text-xs">点击右上角“立即执行安全扫描”或左下角“安全扫描”，即可预览保存前检查结论。</p>
                  </div>
                ) : null}
              </section>

              {/* 3. 参数调试面板 */}
              <section
                id="skill-editor-panel-debug"
                role="tabpanel"
                aria-labelledby="skill-editor-tab-debug"
                hidden={page !== 'debug'}
                className="space-y-4"
              >
                <div>
                  <h3 className="text-base font-semibold">直接参数调试</h3>
                  <p className="mt-1 text-sm leading-6 text-slate-500 dark:text-slate-400">
                    使用隔离沙箱直接调用已保存版本的脚本，适合验证入参校验、返回值格式与边界逻辑。
                  </p>
                </div>

                {skill && ready && revision > 0 ? (
                  <div className="space-y-4">
                    {dirty && (
                      <div className="rounded-lg border border-amber-200 bg-amber-50/70 px-3 py-2 text-xs text-amber-800 dark:border-amber-800/80 dark:bg-amber-950/30 dark:text-amber-200">
                        当前编辑器有尚未保存的修改。下方直接调试将执行服务器已保存的「版本 {revision}」；如需测试最新修改，请先点击右下角“保存脚本技能”。
                      </div>
                    )}
                    <ScriptSkillDirectTest
                      key={revision}
                      botId={botId}
                      name={skill.name}
                      revision={revision}
                      defaultOpen
                      suggestedArgsText={buildDefaultDebugArgs(schema, format)}
                    />
                  </div>
                ) : (
                  <div className="rounded-lg border border-dashed border-slate-200 px-4 py-8 text-center text-sm text-slate-500 dark:border-slate-800 dark:text-slate-400">
                    <Play className="mx-auto mb-2 h-6 w-6 text-slate-400" />
                    <p>新建脚本尚未保存成可执行版本。</p>
                    <p className="mt-1 text-xs">先点击右下角“保存脚本技能”创建版本 1 后，再进行直接参数调试或在“设置 → 技能”中打开源码复查。</p>
                  </div>
                )}
              </section>

              {/* 4. 版本历史面板（仅编辑模式且切入该标签时按需拉取） */}
              {skill && (
                <section
                  id="skill-editor-panel-versions"
                  role="tabpanel"
                  aria-labelledby="skill-editor-tab-versions"
                  hidden={page !== 'versions'}
                  className="space-y-4"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div>
                      <h3 className="text-base font-semibold">版本历史与回滚</h3>
                      <p className="mt-1 text-xs text-slate-500 dark:text-slate-400">
                        每次保存都会保留不可变修订记录，可随时查看源码、载入到编辑器或回滚为新的当前版本。
                      </p>
                    </div>
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      disabled={versionsLoading}
                      onClick={() => setVersionsSeq((v) => v + 1)}
                    >
                      <History className="mr-1.5 h-3.5 w-3.5" />
                      刷新列表
                    </Button>
                  </div>

                  {versionsError && (
                    <p role="alert" className="text-sm text-rose-600 dark:text-rose-400">
                      {versionsError}
                    </p>
                  )}

                  {versionsLoading ? (
                    <p role="status" className="flex items-center gap-2 py-4 text-sm text-slate-500">
                      <Loader2 className="h-4 w-4 animate-spin" />
                      正在读取版本列表…
                    </p>
                  ) : versions.length === 0 ? (
                    <p className="text-sm text-slate-500 dark:text-slate-400">暂无历史版本记录。</p>
                  ) : (
                    <div className="space-y-4">
                      <div className="flex flex-wrap gap-2">
                        {versions.map((ver, idx) => {
                          const isCurrentLatest = idx === 0
                          const isSelected = ver.revision === selectedVer
                          return (
                            <button
                              key={ver.revision}
                              type="button"
                              onClick={() => setSelectedVer(ver.revision)}
                              className={`inline-flex items-center gap-1.5 rounded-md border px-2.5 py-1.5 text-xs font-medium cursor-pointer transition-colors ${
                                isSelected
                                  ? 'border-blue-500 bg-blue-50 text-blue-700 dark:border-blue-400 dark:bg-blue-950/60 dark:text-blue-200'
                                  : 'border-slate-200 bg-white text-slate-700 hover:bg-slate-50 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300 dark:hover:bg-slate-800'
                              }`}
                            >
                              <span>版本 {ver.revision}</span>
                              {isCurrentLatest && (
                                <span className="rounded bg-emerald-100 px-1 py-0.2 text-[10px] text-emerald-700 dark:bg-emerald-900/60 dark:text-emerald-300">
                                  当前
                                </span>
                              )}
                            </button>
                          )
                        })}
                      </div>

                      {versionDetailLoading && (
                        <p role="status" className="flex items-center gap-2 py-3 text-sm text-slate-500">
                          <Loader2 className="h-4 w-4 animate-spin" />
                          正在读取版本 {selectedVer} 完整源码…
                        </p>
                      )}

                      {versionDetail && (
                        <div className="space-y-3">
                          <div className="overflow-hidden rounded-lg border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-950">
                            <CodeEditor
                              filename={`${skill.name}.py`}
                              label={`历史版本 ${versionDetail.revision} 源码`}
                              value={versionDetail.code}
                              readOnly
                              height="14rem"
                            />
                          </div>
                          <div className="flex flex-wrap items-center gap-2">
                            <Button
                              type="button"
                              size="sm"
                              variant="outline"
                              onClick={() => {
                                setCode(versionDetail.code)
                                if (versionDetail.description) setDescription(versionDetail.description)
                                if (versionDetail.schema_format) setFormat(versionDetail.schema_format)
                                if (versionDetail.input_schema) {
                                  setSchema(JSON.stringify(versionDetail.input_schema, null, 2))
                                }
                                setScanReport(null)
                                setAstError(null)
                                setPage('editor')
                                setNotice(`已将版本 ${versionDetail.revision} 的源码与契约载入当前编辑草稿`)
                              }}
                            >
                              载入到编辑器
                            </Button>
                            {isHistoricalSelected && (
                              <Button
                                type="button"
                                size="sm"
                                disabled={rollingBack}
                                onClick={() =>
                                  setConfirmState({
                                    title: `回滚到版本 ${versionDetail.revision}？`,
                                    description: '将复制此历史版本的源码与入参契约并发布为新的当前版本，原有历史继续保留。',
                                    confirmLabel: '确认回滚',
                                    action: () => void handleRollbackToVersion(versionDetail.revision),
                                  })
                                }
                              >
                                <RotateCcw className="mr-1.5 h-3.5 w-3.5" />
                                {rollingBack ? '回滚中…' : '回滚到此版本'}
                              </Button>
                            )}
                          </div>
                        </div>
                      )}
                    </div>
                  )}
                </section>
              )}
            </div>
          </div>

          <footer className={dialogStyles.footer}>
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div aria-live="polite" className="min-w-0 flex-1 basis-48 text-sm">
                {loading ? (
                  <p role="status" className="inline-flex items-center gap-2 text-slate-500 dark:text-slate-400">
                    <Loader2 className="h-4 w-4 animate-spin" />
                    <span>正在读取当前版本…</span>
                  </p>
                ) : error ? (
                  <div className="flex flex-wrap items-center gap-2">
                    <p role="alert" className="text-rose-600 dark:text-rose-400">
                      {error}
                    </p>
                    {skill && !ready && (
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        onClick={() => setReloadSeq((v) => v + 1)}
                      >
                        重新加载
                      </Button>
                    )}
                  </div>
                ) : notice ? (
                  <p role="status" className="inline-flex items-center gap-1.5 text-emerald-700 dark:text-emerald-400">
                    <CheckCircle2 className="h-4 w-4 shrink-0" />
                    <span>{notice}</span>
                  </p>
                ) : dirty ? (
                  <span className="text-slate-500 dark:text-slate-400">有未保存的更改</span>
                ) : null}
              </div>

              <div className="ml-auto flex flex-wrap items-center gap-2">
                <Button
                  type="button"
                  variant="outline"
                  disabled={busy || loading || scanning || !code.trim()}
                  onClick={() => void runDraftSecurityScan()}
                >
                  {scanning ? '扫描中…' : '安全扫描'}
                </Button>
                <Button type="button" variant="outline" disabled={busy || rollingBack} onClick={requestClose}>
                  取消
                </Button>
                <Button
                  type="button"
                  disabled={busy || !ready || loading || Boolean(skill && !revision)}
                  onClick={() => void save()}
                >
                  {busy ? '保存中…' : '保存脚本技能'}
                </Button>
              </div>
            </div>
          </footer>
        </div>
      </dialog>
      {confirmState && (
        <ConfirmationDialog
          title={confirmState.title}
          description={confirmState.description}
          confirmLabel={confirmState.confirmLabel}
          destructive={confirmState.destructive}
          onCancel={() => setConfirmState(null)}
          onConfirm={() => {
            const action = confirmState.action
            setConfirmState(null)
            action()
          }}
        />
      )}
    </>,
    document.body,
  )
}

export function ScriptSkillDirectTest({
  botId,
  name,
  revision,
  defaultOpen = false,
  suggestedArgsText,
}: {
  botId: string
  name: string
  revision: number
  defaultOpen?: boolean
  suggestedArgsText?: string
}) {
  const [argumentsText, setArgumentsText] = useState('{}')
  const [result, setResult] = useState<unknown>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const identity = useRef(getAccessToken())
  const alive = useRef(true)
  const executing = useRef(false)
  useEffect(() => {
    alive.current = true
    return () => {
      alive.current = false
    }
  }, [])
  async function run() {
    if (executing.current || identity.current !== getAccessToken()) return
    let kwargs: unknown
    try {
      kwargs = JSON.parse(argumentsText)
      if (!kwargs || typeof kwargs !== 'object' || Array.isArray(kwargs)) throw new Error()
    } catch {
      setError('调试参数必须是 JSON 对象')
      return
    }
    executing.current = true
    setBusy(true)
    setError('')
    setResult(null)
    try {
      const response = await fetch(
        `/api/agent/bots/${encodeURIComponent(botId)}/script-skills/${encodeURIComponent(name)}/run`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ kwargs, expected_revision: revision }),
        },
      )
      const value = await response.json()
      if (!response.ok) throw new Error(typeof value.detail === 'string' ? value.detail : '直接调试失败')
      if (alive.current && identity.current === getAccessToken()) setResult(value)
    } catch (cause) {
      if (alive.current && identity.current === getAccessToken()) {
        setError(cause instanceof Error ? cause.message : '调试失败')
      }
    } finally {
      executing.current = false
      if (alive.current) setBusy(false)
    }
  }

  const body = (
    <>
      <p className="text-xs text-slate-500">
        使用真实平台能力直接执行当前版本，可能产生业务副作用；需要交互审批的调用会拒绝。聊天运行由智能体组织任务。
      </p>
      <div className="overflow-hidden rounded-lg border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-950">
        <CodeEditor
          filename="arguments.json"
          label="直接调试参数 JSON"
          value={argumentsText}
          onChange={setArgumentsText}
          readOnly={busy}
          height="8rem"
        />
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <Button size="sm" disabled={busy} onClick={() => void run()}>
          {busy ? '执行中…' : '执行参数调试'}
        </Button>
        {suggestedArgsText && suggestedArgsText !== '{}' && (
          <Button
            type="button"
            size="sm"
            variant="outline"
            disabled={busy}
            onClick={() => {
              setArgumentsText(suggestedArgsText)
              setError('')
            }}
          >
            填充契约示例参数
          </Button>
        )}
      </div>
      {error && (
        <p role="alert" className="text-sm text-rose-600">
          {error}
        </p>
      )}
      {result !== null && (
        <pre className="max-h-64 overflow-auto whitespace-pre-wrap break-all rounded-lg border border-slate-200 bg-slate-50 p-3 text-xs dark:border-slate-800 dark:bg-slate-950">
          {JSON.stringify(result, null, 2)}
        </pre>
      )}
    </>
  )

  if (defaultOpen) {
    return <div className="space-y-3">{body}</div>
  }

  return (
    <details className="space-y-3 border-t pt-3">
      <summary className="cursor-pointer text-sm">直接参数调试</summary>
      {body}
    </details>
  )
}
