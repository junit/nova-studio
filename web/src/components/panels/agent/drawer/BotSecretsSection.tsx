import React, { useCallback, useEffect, useState } from 'react'
import { KeyRound, Loader2, RefreshCw, Trash2 } from 'lucide-react'
import { getAccessToken } from '@/lib/auth'
import { extractApiError } from '@/lib/http'

interface BotSecretItem {
  field_name: string
  updated_at?: number
}

interface BotSecretsSectionProps {
  botId: string
  showToast: (toast: { type: 'success' | 'error' | 'info'; message: string }, duration?: number) => void
}

function formatUpdatedAt(ts?: number): string {
  if (!ts) return '-'
  try {
    return new Date(ts * 1000).toLocaleString()
  } catch {
    return '-'
  }
}

export const BotSecretsSection: React.FC<BotSecretsSectionProps> = ({ botId, showToast }) => {
  const [secrets, setSecrets] = useState<BotSecretItem[]>([])
  const [loading, setLoading] = useState(true)
  const [deletingName, setDeletingName] = useState('')
  const [confirmDeleteName, setConfirmDeleteName] = useState('')
  const [error, setError] = useState('')

  const loadSecrets = useCallback(async () => {
    if (!botId) return
    const token = getAccessToken()
    setLoading(true)
    setError('')
    try {
      const headers: Record<string, string> = token ? { Authorization: `Bearer ${token}` } : {}
      const res = await fetch(`/api/agent/bots/${encodeURIComponent(botId)}/secrets`, {
        headers,
        cache: 'no-store',
      })
      if (!res.ok) {
        throw new Error(await extractApiError(res, '无法读取已保存密钥列表'))
      }
      const data = await res.json()
      if (token !== getAccessToken()) return
      setSecrets(Array.isArray(data?.secrets) ? data.secrets : [])
    } catch (err: any) {
      if (token === getAccessToken()) setError(String(err?.message || err))
    } finally {
      if (token === getAccessToken()) setLoading(false)
    }
  }, [botId])

  useEffect(() => {
    void loadSecrets()
  }, [loadSecrets])

  const handleDelete = async (fieldName: string) => {
    if (!fieldName || deletingName) return
    if (confirmDeleteName !== fieldName) {
      setConfirmDeleteName(fieldName)
      return
    }
    setConfirmDeleteName('')
    const token = getAccessToken()
    setDeletingName(fieldName)
    try {
      const headers: Record<string, string> = token ? { Authorization: `Bearer ${token}` } : {}
      const res = await fetch(
        `/api/agent/bots/${encodeURIComponent(botId)}/secrets/${encodeURIComponent(fieldName)}`,
        { method: 'DELETE', headers },
      )
      if (!res.ok) {
        throw new Error(await extractApiError(res, '删除加密密钥失败'))
      }
      setSecrets((prev) => prev.filter((item) => item.field_name !== fieldName))
      showToast({ type: 'success', message: `已删除加密密钥「${fieldName}」` })
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setDeletingName('')
    }
  }

  return (
    <section className="space-y-2 rounded-xl border border-slate-200 bg-white p-3 dark:border-slate-800 dark:bg-slate-900/70">
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-1.5 text-xs font-semibold text-slate-800 dark:text-slate-100">
          <KeyRound className="h-3.5 w-3.5 text-emerald-500" />
          <span>已保存加密密钥</span>
          {secrets.length > 0 && (
            <span className="rounded-full bg-emerald-100 px-1.5 py-0.5 text-[10px] font-medium text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-300">
              {secrets.length}
            </span>
          )}
        </div>
        <button
          type="button"
          onClick={() => void loadSecrets()}
          className="rounded-md p-1 text-slate-500 hover:bg-slate-100 dark:hover:bg-slate-800 cursor-pointer"
          title="刷新密钥列表"
        >
          <RefreshCw className={`h-3 w-3 ${loading ? 'animate-spin' : ''}`} />
        </button>
      </div>
      <p className="text-[11px] leading-relaxed text-slate-500 dark:text-slate-400">
        通过安全加密表单保存的凭据仅以 AES-256-GCM 密文存储，不向模型暴露，也不回显明文。
      </p>
      {error && <p role="alert" className="text-[11px] text-rose-600 dark:text-rose-400">{error}</p>}
      {loading && secrets.length === 0 ? (
        <div className="flex items-center gap-1.5 py-2 text-[11px] text-slate-400">
          <Loader2 className="h-3.5 w-3.5 animate-spin" />
          <span>加载中…</span>
        </div>
      ) : secrets.length === 0 ? (
        <div className="rounded-lg border border-dashed border-slate-200 px-2.5 py-2 text-[11px] text-slate-400 dark:border-slate-800">
          暂无已保存的加密密钥字段
        </div>
      ) : (
        <div className="space-y-1.5">
          {secrets.map((item) => (
            <div
              key={item.field_name}
              className="flex items-center justify-between gap-2 rounded-lg border border-slate-200/80 bg-slate-50/70 px-2.5 py-1.5 dark:border-slate-800 dark:bg-slate-950/60"
            >
              <div className="min-w-0">
                <div className="truncate font-mono text-[11px] font-medium text-slate-800 dark:text-slate-200">
                  {item.field_name}
                </div>
                <div className="text-[10px] text-slate-400">
                  更新于 {formatUpdatedAt(item.updated_at)}
                </div>
              </div>
              {confirmDeleteName === item.field_name ? (
                <div className="inline-flex shrink-0 items-center gap-1">
                  <button
                    type="button"
                    disabled={deletingName === item.field_name}
                    onClick={() => void handleDelete(item.field_name)}
                    className="rounded-md bg-rose-600 px-2 py-1 text-[10px] font-medium text-white hover:bg-rose-700 disabled:opacity-50 cursor-pointer"
                  >
                    确认删除
                  </button>
                  <button
                    type="button"
                    onClick={() => setConfirmDeleteName('')}
                    className="rounded-md px-1.5 py-1 text-[10px] text-slate-500 hover:bg-slate-200/70 dark:text-slate-400 dark:hover:bg-slate-800 cursor-pointer"
                  >
                    取消
                  </button>
                </div>
              ) : (
                <button
                  type="button"
                  disabled={deletingName === item.field_name}
                  onClick={() => void handleDelete(item.field_name)}
                  className="inline-flex shrink-0 items-center gap-1 rounded-md border border-rose-200 bg-rose-50 px-2 py-1 text-[10px] font-medium text-rose-700 hover:bg-rose-100 disabled:opacity-50 dark:border-rose-900/60 dark:bg-rose-950/40 dark:text-rose-300 dark:hover:bg-rose-900/50 cursor-pointer"
                  title={`删除 ${item.field_name}`}
                >
                  {deletingName === item.field_name ? (
                    <Loader2 className="h-3 w-3 animate-spin" />
                  ) : (
                    <Trash2 className="h-3 w-3" />
                  )}
                  <span>删除</span>
                </button>
              )}
            </div>
          ))}
        </div>
      )}
    </section>
  )
}
