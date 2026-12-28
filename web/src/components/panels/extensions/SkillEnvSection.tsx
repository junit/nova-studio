import React, { useCallback, useEffect, useState } from 'react'
import { KeyRound, Loader2, Lock, Plus, Trash2 } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { extRequest } from './types'

interface DeclaredEnvItem {
  name: string
  description: string
  required: boolean
  secret: boolean
  configured: boolean
}

interface ConfiguredEnvItem {
  name: string
  configured: boolean
  declared: boolean
}

interface SkillEnvState {
  asset_id: string
  visibility: string
  declared: DeclaredEnvItem[]
  configured: ConfiguredEnvItem[]
  secrets_available: boolean
}

interface Props {
  assetId: string
  showToast: (toast: { type: 'success' | 'error' | 'info'; message: string }) => void
}

const INPUT =
  'h-9 w-full rounded-lg border border-slate-200 bg-white px-3 text-xs text-slate-900 focus:border-blue-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100'

export const SkillEnvSection: React.FC<Props> = ({ assetId, showToast }) => {
  const [state, setState] = useState<SkillEnvState | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [drafts, setDrafts] = useState<Record<string, string>>({})
  const [savingKey, setSavingKey] = useState('')
  const [newName, setNewName] = useState('')
  const [newValue, setNewValue] = useState('')

  const loadEnv = useCallback(async () => {
    setLoading(true)
    setError('')
    try {
      const data = await extRequest<SkillEnvState>(`/skill-packages/${encodeURIComponent(assetId)}/env`, {
        cache: 'no-store',
      })
      setState(data)
    } catch (err: any) {
      setError(String(err?.message || err))
    } finally {
      setLoading(false)
    }
  }, [assetId])

  useEffect(() => {
    void loadEnv()
  }, [loadEnv])

  const saveEntry = async (name: string, value: string | null) => {
    if (savingKey) return
    const key = name.trim().toUpperCase()
    if (!key) {
      showToast({ type: 'error', message: '请输入环境变量名' })
      return
    }
    if (value !== null && !value) {
      showToast({ type: 'error', message: '变量值不能为空' })
      return
    }
    setSavingKey(key)
    try {
      const next = await extRequest<SkillEnvState>(`/skill-packages/${encodeURIComponent(assetId)}/env`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ values: { [key]: value } }),
      })
      setState(next)
      setDrafts((prev) => {
        const copy = { ...prev }
        delete copy[key]
        return copy
      })
      if (key === newName.trim().toUpperCase()) {
        setNewName('')
        setNewValue('')
      }
      showToast({ type: 'success', message: value === null ? `已清除环境变量 ${key}` : `已加密保存环境变量 ${key}` })
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setSavingKey('')
    }
  }

  if (loading && !state) {
    return (
      <div className="flex items-center justify-center gap-2 py-12 text-xs text-slate-500">
        <Loader2 className="h-4 w-4 animate-spin text-blue-500" />
        <span>正在加载技能环境变量…</span>
      </div>
    )
  }

  if (error && !state) {
    return (
      <div role="alert" className="rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-xs text-rose-700 dark:border-rose-900 dark:bg-rose-950/40 dark:text-rose-300">
        {error}
      </div>
    )
  }

  const declared = state?.declared || []
  const customConfigured = (state?.configured || []).filter((item) => !item.declared)
  const secretsAvailable = state?.secrets_available !== false

  return (
    <div className="space-y-4 text-xs">
      <div className="rounded-xl border border-slate-200 bg-slate-50/70 p-3 text-[11px] leading-5 text-slate-600 dark:border-slate-800 dark:bg-slate-950/50 dark:text-slate-300">
        每个用户的技能环境变量均加密保存在宿主保险箱中（彼此隔离，共享技能包也互不可见）。
        运行时 Python 脚本可通过 <code className="font-mono">get_skill_env(&quot;KEY&quot;)</code> / <code className="font-mono">SKILL_ENV</code> 读取，容器脚本通过标准环境变量读取。
      </div>

      {!secretsAvailable && (
        <div className="rounded-xl border border-amber-200 bg-amber-50 px-3.5 py-2.5 text-[11px] text-amber-800 dark:border-amber-900 dark:bg-amber-950/40 dark:text-amber-200">
          服务端尚未配置扩展主密钥（<code className="font-mono">NOVA_STUDIO_EXTENSION_MASTER_KEY</code>），暂时无法保存加密环境变量。
        </div>
      )}

      {/* Declared Env Vars from SKILL.md */}
      <div className="space-y-2.5">
        <h3 className="flex items-center gap-1.5 text-xs font-semibold text-slate-800 dark:text-slate-100">
          <KeyRound className="h-3.5 w-3.5 text-blue-500" />
          技能声明的环境变量（{declared.length}）
        </h3>
        {declared.length === 0 ? (
          <p className="rounded-xl border border-dashed border-slate-200 px-3 py-4 text-center text-[11px] text-slate-400 dark:border-slate-700">
            当前技能包未在 SKILL.md frontmatter 的 <code className="font-mono">envs</code> 中声明环境变量，如需使用可在下方添加自定义变量。
          </p>
        ) : (
          <div className="space-y-2.5">
            {declared.map((item) => {
              const draft = drafts[item.name] ?? ''
              const busy = savingKey === item.name
              return (
                <div
                  key={item.name}
                  className="space-y-2 rounded-xl border border-slate-200 bg-white p-3 dark:border-slate-800 dark:bg-slate-900"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <code className="font-mono text-xs font-semibold text-slate-900 dark:text-slate-100">
                        {item.name}
                      </code>
                      {item.required && (
                        <span className="rounded bg-rose-50 px-1.5 py-0.5 text-[10px] font-medium text-rose-700 dark:bg-rose-950/50 dark:text-rose-300">
                          必填
                        </span>
                      )}
                      {item.configured && (
                        <span className="inline-flex items-center gap-0.5 rounded bg-emerald-50 px-1.5 py-0.5 text-[10px] font-medium text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-300">
                          <Lock className="h-2.5 w-2.5" />
                          已加密保存
                        </span>
                      )}
                    </div>
                    {item.configured && (
                      <button
                        type="button"
                        disabled={busy || !secretsAvailable}
                        onClick={() => void saveEntry(item.name, null)}
                        className="text-[10px] text-rose-600 hover:underline disabled:opacity-40 dark:text-rose-400 cursor-pointer"
                      >
                        清除已保存
                      </button>
                    )}
                  </div>
                  {item.description && (
                    <p className="text-[11px] text-slate-500 dark:text-slate-400">{item.description}</p>
                  )}
                  <div className="flex items-center gap-2">
                    <input
                      type={item.secret ? 'password' : 'text'}
                      aria-label={`环境变量 ${item.name} 的值`}
                      className={INPUT + ' flex-1'}
                      disabled={!secretsAvailable || busy}
                      value={draft}
                      onChange={(e) => setDrafts((prev) => ({ ...prev, [item.name]: e.target.value }))}
                      placeholder={item.configured ? '留空保留已保存值，输入新值可覆盖' : '输入变量值后点击保存'}
                    />
                    <Button
                      type="button"
                      size="sm"
                      disabled={!secretsAvailable || busy || !draft}
                      onClick={() => void saveEntry(item.name, draft)}
                      className="h-9 px-3 text-xs cursor-pointer"
                    >
                      {busy ? '保存中…' : '保存'}
                    </Button>
                  </div>
                </div>
              )
            })}
          </div>
        )}
      </div>

      {/* Custom User Env Vars */}
      <div className="space-y-2.5 border-t border-slate-200 pt-4 dark:border-slate-800">
        <h3 className="text-xs font-semibold text-slate-800 dark:text-slate-100">
          自定义环境变量（{customConfigured.length}）
        </h3>
        {customConfigured.length > 0 && (
          <div className="space-y-1.5">
            {customConfigured.map((item) => (
              <div
                key={item.name}
                className="flex items-center justify-between gap-2 rounded-lg border border-slate-200 bg-white px-3 py-2 dark:border-slate-800 dark:bg-slate-900"
              >
                <div className="flex items-center gap-2">
                  <code className="font-mono text-xs font-medium text-slate-800 dark:text-slate-100">
                    {item.name}
                  </code>
                  <span className="inline-flex items-center gap-0.5 rounded bg-emerald-50 px-1.5 py-0.5 text-[10px] font-medium text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-300">
                    <Lock className="h-2.5 w-2.5" />
                    已加密保存
                  </span>
                </div>
                <button
                  type="button"
                  disabled={savingKey === item.name || !secretsAvailable}
                  onClick={() => void saveEntry(item.name, null)}
                  className="rounded p-1 text-slate-400 hover:bg-rose-50 hover:text-rose-600 disabled:opacity-40 dark:hover:bg-rose-950/40 cursor-pointer"
                  title={`删除 ${item.name}`}
                  aria-label={`删除环境变量 ${item.name}`}
                >
                  <Trash2 className="h-3.5 w-3.5" />
                </button>
              </div>
            ))}
          </div>
        )}

        <div className="grid grid-cols-1 gap-2 sm:grid-cols-[1fr_1fr_auto]">
          <input
            aria-label="自定义环境变量名"
            className={INPUT + ' font-mono uppercase'}
            disabled={!secretsAvailable || Boolean(savingKey)}
            value={newName}
            onChange={(e) => setNewName(e.target.value.toUpperCase())}
            placeholder="变量名（如 API_TOKEN）"
          />
          <input
            type="password"
            aria-label="自定义环境变量值"
            className={INPUT}
            disabled={!secretsAvailable || Boolean(savingKey)}
            value={newValue}
            onChange={(e) => setNewValue(e.target.value)}
            placeholder="输入变量值（加密保存）"
          />
          <Button
            type="button"
            size="sm"
            variant="outline"
            disabled={!secretsAvailable || Boolean(savingKey) || !newName.trim() || !newValue}
            onClick={() => void saveEntry(newName, newValue)}
            className="h-9 gap-1 px-3 text-xs cursor-pointer"
          >
            <Plus className="h-3.5 w-3.5" />
            <span>添加</span>
          </Button>
        </div>
        <p className="text-[10px] text-slate-400">
          变量名仅允许大写字母、数字与下划线，不能以数字开头，且不能使用 PATH / HOME / NOVA_STUDIO_* 等系统保留名。
        </p>
      </div>
    </div>
  )
}
