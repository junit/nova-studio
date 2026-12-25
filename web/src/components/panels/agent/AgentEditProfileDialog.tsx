import React from 'react'
import { Edit3 } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { getServiceProtocolMeta } from '@/lib/protocol-ui-adapters'
import type { CloudService } from '@/stores/apiStore'

export interface EditProfileFormData {
  name: string
  avatar: string
  description: string
  service_scope: string
  reasoning_effort: '' | 'default' | 'off' | 'low' | 'medium' | 'high'
}

export interface AgentEditProfileDialogProps {
  open: boolean
  data: EditProfileFormData
  onChange: React.Dispatch<React.SetStateAction<EditProfileFormData>>
  onClose: () => void
  onSave: () => void
  saving: boolean
  avatarPresets: string[]
  availableServices: CloudService[]
}

export const AgentEditProfileDialog: React.FC<AgentEditProfileDialogProps> = ({
  open,
  data,
  onChange,
  onClose,
  onSave,
  saving,
  avatarPresets,
  availableServices,
}) => {
  if (!open) return null

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/60 backdrop-blur-xs p-4">
      <div className="w-full max-w-md bg-white dark:bg-slate-900 rounded-2xl border border-slate-200 dark:border-slate-800 p-4 sm:p-5 shadow-2xl space-y-4 max-h-[92vh] overflow-y-auto">
        <div className="flex items-center justify-between border-b border-slate-100 dark:border-slate-800 pb-3">
          <h3 className="text-sm font-bold text-slate-900 dark:text-slate-100 flex items-center gap-2">
            <Edit3 className="h-4 w-4 text-blue-500" />
            <span>编辑智能体资料</span>
          </h3>
          <button
            type="button"
            onClick={onClose}
            className="text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 cursor-pointer text-lg leading-none"
          >
            &times;
          </button>
        </div>

        <div className="space-y-3.5 text-xs">
          <div>
            <label className="block text-slate-600 dark:text-slate-400 mb-1.5 font-medium">选择或输入头像 (Emoji)</label>
            <div className="flex items-center gap-2 mb-2">
              <div className="w-10 h-10 rounded-xl bg-blue-50 dark:bg-blue-950/60 border border-blue-200 dark:border-blue-800 flex items-center justify-center text-xl shrink-0">
                {data.avatar || '🤖'}
              </div>
              <input
                type="text"
                value={data.avatar}
                onChange={(e) => onChange({ ...data, avatar: e.target.value })}
                placeholder="Emoji"
                maxLength={4}
                className="w-20 px-3 py-2 rounded-xl bg-slate-50 dark:bg-slate-950 border border-slate-200 dark:border-slate-800 text-xs text-center font-mono"
              />
              <span className="text-[11px] text-slate-400">点击下方快速预设：</span>
            </div>
            <div className="flex flex-wrap gap-1.5 p-2 rounded-xl bg-slate-50 dark:bg-slate-950 border border-slate-200 dark:border-slate-800">
              {avatarPresets.map((emoji) => (
                <button
                  key={emoji}
                  type="button"
                  onClick={() => onChange({ ...data, avatar: emoji })}
                  className={`w-7 h-7 rounded-lg text-sm flex items-center justify-center transition-all cursor-pointer ${
                    data.avatar === emoji
                      ? 'bg-blue-100 dark:bg-blue-900 border border-blue-400 scale-110 shadow-2xs'
                      : 'hover:bg-white dark:hover:bg-slate-800'
                  }`}
                >
                  {emoji}
                </button>
              ))}
            </div>
          </div>

          <div>
            <label className="block text-slate-600 dark:text-slate-400 mb-1 font-medium">智能体名称</label>
            <input
              type="text"
              value={data.name}
              onChange={(e) => onChange({ ...data, name: e.target.value })}
              placeholder="如: 群组风控助手"
              className="w-full px-3 py-2 rounded-xl bg-slate-50 dark:bg-slate-950 border border-slate-200 dark:border-slate-800 text-xs font-medium"
            />
          </div>

          <div>
            <label className="block text-slate-600 dark:text-slate-400 mb-1 font-medium">业务职责与定位描述</label>
            <textarea
              value={data.description}
              onChange={(e) => onChange({ ...data, description: e.target.value })}
              placeholder="简要描述该智能体的专属场景和分工..."
              rows={3}
              className="w-full px-3 py-2 rounded-xl bg-slate-50 dark:bg-slate-950 border border-slate-200 dark:border-slate-800 text-xs resize-none"
            />
          </div>

          <div>
            <label className="block text-slate-600 dark:text-slate-400 mb-1 font-medium">能力装配模式</label>
            <select
              value={data.service_scope}
              onChange={(e) => onChange({ ...data, service_scope: e.target.value })}
              className="w-full px-3 py-2 rounded-xl bg-slate-50 dark:bg-slate-950 border border-slate-200 dark:border-slate-800 text-xs font-medium"
            >
              <option value="none">轻量对话模式 (none · 免挂载业务接口，无沙箱)</option>
              <option value="all">全量业务模式 (all · 全部已接入云与自定义服务 + 沙箱)</option>
              {availableServices.map((svc) => {
                const meta = getServiceProtocolMeta(svc)
                return (
                  <option key={svc.id} value={svc.id.toLowerCase()}>
                    指定业务域 ({svc.id} · {svc.name} [{meta.label}])
                  </option>
                )
              })}
              {data.service_scope &&
                data.service_scope !== 'none' &&
                data.service_scope !== 'all' &&
                !availableServices.some((s) => s.id.toLowerCase() === data.service_scope.toLowerCase()) && (
                  <option value={data.service_scope}>
                    指定域 ({data.service_scope})
                  </option>
                )}
            </select>
            <p className="text-[10px] text-slate-400 mt-1">
              切换模式后下一轮对话即刻生效；历史与人设保持兼容，也可随时在顶部快捷切换。
            </p>
          </div>

          <div>
            <label className="block text-slate-600 dark:text-slate-400 mb-1 font-medium">专属思考强度</label>
            <select
              value={data.reasoning_effort}
              onChange={(e) =>
                onChange({
                  ...data,
                  reasoning_effort: e.target.value as EditProfileFormData['reasoning_effort'],
                })
              }
              className="w-full px-3 py-2 rounded-xl bg-slate-50 dark:bg-slate-950 border border-slate-200 dark:border-slate-800 text-xs font-medium"
            >
              <option value="">继承全局默认</option>
              <option value="default">跟随模型自身默认</option>
              <option value="off">关闭思考（极速省 token）</option>
              <option value="low">轻度思考</option>
              <option value="medium">中度思考</option>
              <option value="high">深度思考</option>
            </select>
            <p className="text-[10px] text-slate-400 mt-1">
              日常巡检建议设为「关闭」或「轻度」，复杂分析可保持「中度 / 深度」；不支持的网关会自动降级。
            </p>
          </div>
        </div>

        <div className="flex items-center justify-end gap-2 pt-2 border-t border-slate-100 dark:border-slate-800">
          <Button
            variant="outline"
            size="sm"
            onClick={onClose}
            disabled={saving}
            className="cursor-pointer"
          >
            取消
          </Button>
          <Button
            size="sm"
            onClick={onSave}
            disabled={saving || !data.name.trim()}
            className="bg-blue-600 hover:bg-blue-500 text-white font-semibold cursor-pointer"
          >
            {saving ? '保存中...' : '保存资料'}
          </Button>
        </div>
      </div>
    </div>
  )
}
