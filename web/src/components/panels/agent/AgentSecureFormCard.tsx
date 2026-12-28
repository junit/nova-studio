import React, { useEffect, useState } from 'react'
import { CheckCircle2, Eye, EyeOff, Loader2, Lock, ShieldCheck, XCircle } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import {
  canSubmitSecureForm,
  SECURE_FORM_STATUS_LABELS,
  targetKindLabel,
} from '@/lib/agent-secure-forms'
import type { AgentSecureFormData } from '@/lib/agent-secure-forms'

interface AgentSecureFormCardProps {
  form: AgentSecureFormData
  onSubmit?: (values: Record<string, string>) => Promise<boolean>
  onCancel?: () => Promise<boolean>
  isSubmitting?: boolean
}

export const AgentSecureFormCard: React.FC<AgentSecureFormCardProps> = ({
  form,
  onSubmit,
  onCancel,
  isSubmitting = false,
}) => {
  const [draftValues, setDraftValues] = useState<Record<string, string>>({})
  const [revealed, setRevealed] = useState<Record<string, boolean>>({})

  useEffect(() => {
    setDraftValues({})
    setRevealed({})
  }, [form.form_id, form.status])

  const isPending = form.status === 'pending'
  const interactive = isPending && Boolean(onSubmit)
  const submittable = canSubmitSecureForm(draftValues, form.fields)

  const handleSubmit = async (event: React.FormEvent) => {
    event.preventDefault()
    if (!interactive || !submittable || isSubmitting) return
    const payload: Record<string, string> = {}
    for (const field of form.fields) {
      const value = draftValues[field.name] ?? ''
      if (value) payload[field.name] = value
    }
    const ok = await onSubmit?.(payload)
    if (ok) {
      // Clear secret values from React component state immediately after encrypted persistence.
      setDraftValues({})
      setRevealed({})
    }
  }

  const tone = interactive
    ? 'border-emerald-300 dark:border-emerald-800 bg-emerald-50/40 dark:bg-emerald-950/20 shadow-md'
    : form.status === 'submitted'
      ? 'border-emerald-300 dark:border-emerald-800 bg-emerald-50/60 dark:bg-emerald-950/30'
      : 'border-slate-300 dark:border-slate-700 bg-slate-50 dark:bg-slate-900'

  return (
    <form
      onSubmit={handleSubmit}
      className={`w-full my-2.5 p-3.5 rounded-2xl border text-xs space-y-3 ${tone}`}
      aria-label="加密凭据表单"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2 font-semibold text-slate-800 dark:text-slate-100">
          {form.status === 'submitted' ? (
            <CheckCircle2 className="h-4 w-4 text-emerald-600 dark:text-emerald-400" />
          ) : form.status === 'cancelled' || form.status === 'expired' || form.status === 'closed' ? (
            <XCircle className="h-4 w-4 text-slate-500 dark:text-slate-400" />
          ) : (
            <Lock className="h-4 w-4 text-emerald-600 dark:text-emerald-400" />
          )}
          <span>{form.title}</span>
        </div>
        <div className="flex items-center gap-1.5">
          <Badge variant="outline" className="text-[10px] gap-1 border-emerald-300 dark:border-emerald-800 text-emerald-700 dark:text-emerald-300">
            <ShieldCheck className="h-3 w-3" />
            加密直填 · 不经过大模型
          </Badge>
          <Badge variant="secondary" className="text-[10px]">
            {targetKindLabel(form.target_kind)}
          </Badge>
          {!isPending && (
            <Badge variant="outline" className="text-[10px]">
              {SECURE_FORM_STATUS_LABELS[form.status]}
            </Badge>
          )}
        </div>
      </div>

      {form.description && (
        <p className="text-[11px] leading-relaxed text-slate-600 dark:text-slate-300">
          {form.description}
        </p>
      )}

      {isPending ? (
        <div className="space-y-2.5">
          {form.fields.map((field) => {
            const isSecret = field.secret !== false
            const showPlain = Boolean(revealed[field.name])
            return (
              <div key={field.name} className="space-y-1">
                <label
                  htmlFor={`sform-${form.form_id}-${field.name}`}
                  className="flex items-center gap-1.5 text-[11px] font-medium text-slate-700 dark:text-slate-200"
                >
                  <span>{field.label}</span>
                  {field.required && <span className="text-rose-500">*</span>}
                  <code className="text-[10px] text-slate-400 font-mono">{field.name}</code>
                </label>
                {field.description && (
                  <p className="text-[10px] text-slate-500 dark:text-slate-400">{field.description}</p>
                )}
                <div className="relative flex items-center">
                  <input
                    id={`sform-${form.form_id}-${field.name}`}
                    type={isSecret && !showPlain ? 'password' : 'text'}
                    autoComplete="off"
                    value={draftValues[field.name] ?? ''}
                    placeholder={field.placeholder || (isSecret ? '输入后将直接加密保存' : '请输入')}
                    disabled={isSubmitting}
                    onChange={(event) =>
                      setDraftValues((prev) => ({ ...prev, [field.name]: event.target.value }))
                    }
                    className="w-full rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-950 px-2.5 py-1.5 pr-8 text-xs text-slate-900 dark:text-slate-100 placeholder:text-slate-400 focus:outline-none focus:ring-2 focus:ring-emerald-500/40"
                  />
                  {isSecret && (
                    <button
                      type="button"
                      tabIndex={-1}
                      onClick={() =>
                        setRevealed((prev) => ({ ...prev, [field.name]: !prev[field.name] }))
                      }
                      aria-label={showPlain ? '隐藏内容' : '显示内容'}
                      className="absolute right-2 text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 cursor-pointer"
                    >
                      {showPlain ? <EyeOff className="h-3.5 w-3.5" /> : <Eye className="h-3.5 w-3.5" />}
                    </button>
                  )}
                </div>
              </div>
            )
          })}

          <div className="flex items-center justify-end gap-2 pt-1">
            {onCancel && (
              <Button
                type="button"
                size="sm"
                variant="ghost"
                disabled={isSubmitting}
                onClick={() => void onCancel()}
                className="h-7 px-2.5 text-xs"
              >
                取消
              </Button>
            )}
            <Button
              type="submit"
              size="sm"
              disabled={!submittable || isSubmitting}
              className="h-7 px-3 text-xs bg-emerald-600 hover:bg-emerald-700 text-white"
            >
              {isSubmitting && <Loader2 className="h-3 w-3 animate-spin mr-1" />}
              安全保存并继续
            </Button>
          </div>
        </div>
      ) : (
        <div className="text-[11px] text-slate-600 dark:text-slate-300">
          {form.status === 'submitted' && (form.saved_fields?.length || 0) > 0 ? (
            <span>
              已安全保存字段：<code className="font-mono text-emerald-700 dark:text-emerald-300">{form.saved_fields!.join(', ')}</code>
            </span>
          ) : (
            <span>{SECURE_FORM_STATUS_LABELS[form.status]}</span>
          )}
        </div>
      )}
    </form>
  )
}
