import React, { useEffect, useMemo, useState } from 'react'
import {
  Check,
  Code2,
  Copy,
  Download,
  Eye,
  EyeOff,
  ShieldAlert,
  WrapText,
  X,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { copyText } from '@/lib/clipboard'
import {
  CODEGEN_LANGUAGES,
  type CodegenLanguage,
  generateCodeSnippet,
  parseCurlToCodegenInput,
} from '@/lib/codegen'
import {
  CODEGEN_LANG_META,
  type CodeTokenKind,
  tokenizeCodeLine,
} from '@/lib/code-highlight'

export interface CodegenModalProps {
  open: boolean
  onClose: () => void
  maskedCurl: string
  executableCurl: string
  hasRealCredentials: boolean
  onNotify?: (type: 'success' | 'warning' | 'error', message: string) => void
}

const TOKEN_CLASSES: Record<CodeTokenKind, string> = {
  plain: 'text-slate-800 dark:text-slate-100',
  keyword: 'text-violet-700 dark:text-violet-300 font-semibold',
  string: 'text-emerald-700 dark:text-emerald-300',
  url: 'text-blue-700 dark:text-sky-300',
  comment: 'text-slate-400 dark:text-slate-500 italic',
  number: 'text-amber-700 dark:text-amber-300',
  flag: 'text-sky-700 dark:text-cyan-300 font-medium',
}

export const CodegenModal: React.FC<CodegenModalProps> = ({
  open,
  onClose,
  maskedCurl,
  executableCurl,
  hasRealCredentials,
  onNotify,
}) => {
  const [lang, setLang] = useState<CodegenLanguage>('curl')
  const [showPlain, setShowPlain] = useState(false)
  const [wrap, setWrap] = useState(false)
  const [copied, setCopied] = useState(false)

  // Always reset credential reveal state when closing modal or switching request
  useEffect(() => {
    setShowPlain(false)
    setCopied(false)
  }, [open, maskedCurl])

  useEffect(() => {
    if (!open) return
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose()
    }
    document.addEventListener('keydown', onKeyDown)
    return () => document.removeEventListener('keydown', onKeyDown)
  }, [open, onClose])

  const activeCurl = hasRealCredentials && showPlain ? executableCurl : maskedCurl

  const snippet = useMemo(() => {
    const parsedInput = parseCurlToCodegenInput(activeCurl)
    return generateCodeSnippet(lang, parsedInput, activeCurl)
  }, [lang, activeCurl])

  const tokenizedLines = useMemo(
    () => snippet.split('\n').map((line) => tokenizeCodeLine(line, lang)),
    [snippet, lang]
  )

  if (!open) return null

  const meta = CODEGEN_LANG_META[lang]

  const handleCopy = async () => {
    const ok = await copyText(snippet)
    if (ok) {
      setCopied(true)
      setTimeout(() => setCopied(false), 1800)
      if (hasRealCredentials && showPlain) {
        onNotify?.('warning', '已复制包含真实凭据的代码片段，请妥善保管勿外泄！')
      } else {
        onNotify?.('success', `已复制 ${meta.label} 脱敏代码片段`)
      }
    } else {
      onNotify?.('error', '复制失败，请检查剪贴板权限')
    }
  }

  const handleDownload = () => {
    try {
      const blob = new Blob([snippet], { type: meta.mime })
      const url = URL.createObjectURL(blob)
      const a = document.createElement('a')
      a.href = url
      a.download = meta.filename
      document.body.appendChild(a)
      a.click()
      document.body.removeChild(a)
      URL.revokeObjectURL(url)
      onNotify?.('success', `已下载 ${meta.filename}`)
    } catch {
      onNotify?.('error', '下载失败，请直接复制代码')
    }
  }

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/50 backdrop-blur-[1px] p-4"
      onClick={onClose}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label="生成调用代码"
        onClick={(e) => e.stopPropagation()}
        className="w-full max-w-4xl rounded-2xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 shadow-2xl overflow-hidden flex flex-col max-h-[86vh] h-[min(640px,86vh)]"
      >
        {/* Header */}
        <div className="flex items-center justify-between gap-4 px-5 py-3.5 border-b border-slate-200 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-950/60 shrink-0">
          <div className="flex items-center gap-2.5 min-w-0">
            <div className="flex h-8 w-8 items-center justify-center rounded-lg bg-blue-100 dark:bg-blue-950/70 text-blue-600 dark:text-blue-400 shrink-0">
              <Code2 className="h-4 w-4" />
            </div>
            <div className="min-w-0">
              <h3 className="text-sm font-bold text-slate-900 dark:text-slate-100">
                生成调用代码
              </h3>
              <p className="text-[11px] text-slate-500 dark:text-slate-400 truncate">
                默认隐藏敏感凭据；支持复制或下载为源码文件
              </p>
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="p-1.5 rounded-lg text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 hover:bg-slate-200/60 dark:hover:bg-slate-800 cursor-pointer shrink-0"
            title="关闭 (Esc)"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        {/* Two-column body (stacks cleanly on narrow screens) */}
        <div className="flex-1 min-h-0 flex flex-col sm:flex-row overflow-hidden">
          {/* Language sidebar */}
          <nav
            aria-label="选择编程语言"
            className="shrink-0 sm:w-48 border-b sm:border-b-0 sm:border-r border-slate-200 dark:border-slate-800 bg-slate-50/60 dark:bg-slate-950/40 p-2 flex sm:flex-col gap-1 overflow-x-auto sm:overflow-y-auto"
          >
            {CODEGEN_LANGUAGES.map((item) => {
              const info = CODEGEN_LANG_META[item.id]
              const active = lang === item.id
              return (
                <button
                  key={item.id}
                  type="button"
                  onClick={() => setLang(item.id)}
                  className={`flex items-center sm:items-start justify-between sm:flex-col gap-0.5 px-3 py-2 rounded-lg text-left transition-colors cursor-pointer shrink-0 border ${
                    active
                      ? 'bg-white dark:bg-slate-800 text-blue-600 dark:text-blue-300 border-blue-200/80 dark:border-blue-800/80 shadow-2xs'
                      : 'text-slate-600 dark:text-slate-400 border-transparent hover:bg-slate-200/50 dark:hover:bg-slate-800/60 hover:text-slate-900 dark:hover:text-slate-100'
                  }`}
                >
                  <div className="flex items-center justify-between w-full gap-2">
                    <span className="text-xs font-semibold">{info.label}</span>
                    <span className="hidden sm:inline font-mono text-[10px] text-slate-400 dark:text-slate-500">
                      {info.libHint}
                    </span>
                  </div>
                  <span className="hidden sm:inline font-mono text-[10px] text-slate-400 dark:text-slate-500">
                    {info.filename}
                  </span>
                </button>
              )
            })}
          </nav>

          {/* Code panel */}
          <div className="flex-1 min-w-0 min-h-0 flex flex-col bg-white dark:bg-slate-900">
            {/* Code toolbar */}
            <div className="flex flex-wrap items-center justify-between gap-2 px-4 py-2 border-b border-slate-200/80 dark:border-slate-800 bg-white dark:bg-slate-900 shrink-0">
              <div className="flex items-center gap-2 min-w-0">
                <span className="font-mono text-xs font-semibold text-slate-700 dark:text-slate-200">
                  {meta.filename}
                </span>
                <span className="text-[10px] font-mono text-slate-400 dark:text-slate-500">
                  {tokenizedLines.length} 行 · {snippet.length} 字符
                </span>
              </div>

              <div className="flex items-center gap-1.5 flex-wrap">
                <button
                  type="button"
                  onClick={() => setWrap((w) => !w)}
                  aria-pressed={wrap}
                  className={`inline-flex items-center gap-1 h-7 px-2 rounded-md border text-[11px] font-medium cursor-pointer transition-colors ${
                    wrap
                      ? 'bg-blue-50 dark:bg-blue-950/50 text-blue-700 dark:text-blue-300 border-blue-200 dark:border-blue-800'
                      : 'bg-slate-50 dark:bg-slate-850 text-slate-600 dark:text-slate-300 border-slate-200 dark:border-slate-750 hover:bg-slate-100 dark:hover:bg-slate-800'
                  }`}
                  title="切换自动换行"
                >
                  <WrapText className="h-3 w-3" />
                  <span className="hidden sm:inline">自动换行</span>
                </button>

                {hasRealCredentials && (
                  <button
                    type="button"
                    onClick={() => setShowPlain((v) => !v)}
                    className={`inline-flex items-center gap-1 h-7 px-2.5 rounded-md border text-[11px] font-medium cursor-pointer transition-colors ${
                      showPlain
                        ? 'bg-amber-50 dark:bg-amber-950/40 text-amber-700 dark:text-amber-300 border-amber-300 dark:border-amber-700'
                        : 'bg-slate-50 dark:bg-slate-850 text-slate-600 dark:text-slate-300 border-slate-200 dark:border-slate-750 hover:bg-slate-100 dark:hover:bg-slate-800'
                    }`}
                  >
                    {showPlain ? <EyeOff className="h-3 w-3" /> : <Eye className="h-3 w-3" />}
                    <span>{showPlain ? '隐藏凭据' : '显示真实凭据'}</span>
                  </button>
                )}

                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={handleDownload}
                  className="h-7 px-2.5 text-[11px] gap-1 cursor-pointer border-slate-200 dark:border-slate-750"
                  title={`下载为 ${meta.filename}`}
                >
                  <Download className="h-3 w-3" />
                  <span className="hidden sm:inline">下载</span>
                </Button>

                <Button
                  type="button"
                  size="sm"
                  onClick={() => void handleCopy()}
                  className="h-7 px-3 text-[11px] bg-blue-600 hover:bg-blue-700 text-white cursor-pointer gap-1 font-semibold"
                >
                  {copied ? <Check className="h-3 w-3" /> : <Copy className="h-3 w-3" />}
                  <span>{copied ? '已复制' : '复制代码'}</span>
                </Button>
              </div>
            </div>

            {hasRealCredentials && showPlain && (
              <div className="flex items-center gap-1.5 px-4 py-1.5 bg-amber-50 dark:bg-amber-950/40 border-b border-amber-200 dark:border-amber-800 text-[11px] text-amber-800 dark:text-amber-300 shrink-0">
                <ShieldAlert className="h-3.5 w-3.5 shrink-0" />
                <span>当前展示包含实时有效签名/凭据，可直接运行，请勿粘贴到工单或公开群聊。</span>
              </div>
            )}

            {/* Theme-adaptive highlighted code surface */}
            <div
              data-testid="codegen-surface"
              className="flex-1 overflow-auto bg-slate-50 dark:bg-slate-950 text-slate-800 dark:text-slate-100 p-4 font-mono text-xs leading-6"
            >
              <table className="border-collapse w-full">
                <tbody>
                  {tokenizedLines.map((tokens, lineIdx) => (
                    <tr key={lineIdx} className="align-top">
                      <td
                        aria-hidden="true"
                        className="pr-4 text-right select-none text-[11px] text-slate-400 dark:text-slate-600 tabular-nums w-8 shrink-0"
                      >
                        {lineIdx + 1}
                      </td>
                      <td
                        className={
                          wrap ? 'whitespace-pre-wrap break-all' : 'whitespace-pre'
                        }
                      >
                        {tokens.length === 0 ? (
                          ' '
                        ) : (
                          tokens.map((tok, tokIdx) => (
                            <span key={tokIdx} className={TOKEN_CLASSES[tok.kind]}>
                              {tok.text}
                            </span>
                          ))
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        </div>
      </div>
    </div>
  )
}
