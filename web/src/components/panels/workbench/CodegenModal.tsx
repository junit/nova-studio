import React, { useMemo, useState } from 'react'
import { Check, Code2, Copy, Eye, EyeOff, ShieldAlert, X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { copyText } from '@/lib/clipboard'
import {
  CODEGEN_LANGUAGES,
  type CodegenLanguage,
  generateCodeSnippet,
  parseCurlToCodegenInput,
} from '@/lib/codegen'

export interface CodegenModalProps {
  open: boolean
  onClose: () => void
  maskedCurl: string
  executableCurl: string
  hasRealCredentials: boolean
  onNotify?: (type: 'success' | 'warning' | 'error', message: string) => void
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
  const [copied, setCopied] = useState(false)

  const activeCurl = hasRealCredentials && showPlain ? executableCurl : maskedCurl

  const snippet = useMemo(() => {
    const parsedInput = parseCurlToCodegenInput(activeCurl)
    return generateCodeSnippet(lang, parsedInput, activeCurl)
  }, [lang, activeCurl])

  if (!open) return null

  const handleCopy = async () => {
    const ok = await copyText(snippet)
    if (ok) {
      setCopied(true)
      setTimeout(() => setCopied(false), 1800)
      if (hasRealCredentials && showPlain) {
        onNotify?.('warning', '已复制包含真实凭据的代码片段，请妥善保管勿外泄！')
      } else {
        onNotify?.('success', '已复制脱敏代码片段')
      }
    } else {
      onNotify?.('error', '复制失败，请检查剪贴板权限')
    }
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/50 backdrop-blur-[1px] p-4">
      <div className="w-full max-w-3xl rounded-2xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 shadow-2xl overflow-hidden flex flex-col max-h-[85vh]">
        <div className="flex items-center justify-between px-4 py-3 border-b border-slate-200 dark:border-slate-800">
          <div className="flex items-center gap-2">
            <Code2 className="h-4 w-4 text-blue-600 dark:text-blue-400" />
            <h3 className="text-sm font-bold text-slate-800 dark:text-slate-100">
              生成调用代码
            </h3>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="p-1 rounded-md text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 cursor-pointer"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="flex flex-wrap items-center justify-between gap-2 px-4 py-2 border-b border-slate-100 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-850">
          <div className="flex items-center gap-1 overflow-x-auto">
            {CODEGEN_LANGUAGES.map((item) => (
              <button
                key={item.id}
                type="button"
                onClick={() => setLang(item.id)}
                className={`px-3 py-1 rounded-md text-xs font-medium cursor-pointer transition-colors shrink-0 ${
                  lang === item.id
                    ? 'bg-blue-600 text-white shadow-2xs'
                    : 'text-slate-600 dark:text-slate-300 hover:bg-slate-200/70 dark:hover:bg-slate-700'
                }`}
              >
                {item.label}
              </button>
            ))}
          </div>

          <div className="flex items-center gap-2">
            {hasRealCredentials && (
              <button
                type="button"
                onClick={() => setShowPlain((v) => !v)}
                className={`inline-flex items-center gap-1 h-7 px-2.5 rounded-md border text-[11px] font-medium cursor-pointer ${
                  showPlain
                    ? 'bg-amber-50 dark:bg-amber-950/40 text-amber-700 dark:text-amber-300 border-amber-300 dark:border-amber-700'
                    : 'bg-white dark:bg-slate-900 text-slate-600 dark:text-slate-300 border-slate-200 dark:border-slate-700'
                }`}
              >
                {showPlain ? <EyeOff className="h-3 w-3" /> : <Eye className="h-3 w-3" />}
                {showPlain ? '隐藏凭据' : '显示可执行凭据'}
              </button>
            )}
            <Button
              type="button"
              size="sm"
              onClick={() => void handleCopy()}
              className="h-7 px-3 text-xs bg-slate-900 dark:bg-slate-100 text-white dark:text-slate-900 hover:opacity-90 cursor-pointer gap-1"
            >
              {copied ? <Check className="h-3 w-3" /> : <Copy className="h-3 w-3" />}
              {copied ? '已复制' : '复制代码'}
            </Button>
          </div>
        </div>

        {hasRealCredentials && showPlain && (
          <div className="flex items-center gap-1.5 px-4 py-1.5 bg-amber-50 dark:bg-amber-950/40 border-b border-amber-200 dark:border-amber-800 text-[11px] text-amber-800 dark:text-amber-300">
            <ShieldAlert className="h-3.5 w-3.5 shrink-0" />
            <span>当前展示包含实时有效签名/凭据，可直接运行，但切勿粘贴到工单或公开群聊。</span>
          </div>
        )}

        <div className="flex-1 overflow-auto p-4 bg-slate-950">
          <pre className="text-xs font-mono text-slate-100 leading-relaxed whitespace-pre overflow-x-auto">
            {snippet}
          </pre>
        </div>
      </div>
    </div>
  )
}
