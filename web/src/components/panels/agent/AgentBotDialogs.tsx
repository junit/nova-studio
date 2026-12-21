import React from 'react'
import { Bot, CheckCircle2, Loader2, Lock, RefreshCw, Sparkles, Trash2 } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { getServiceProtocolMeta } from '@/lib/protocol-ui-adapters'
import type { CloudService } from '@/stores/apiStore'
import type { BotSummary } from './drawer/types'

export interface NewBotFormData {
  name: string
  goal: string
  avatar: string
  service_scope: string
}

export interface BotTemplateOption {
  id: string
  name: string
  avatar: string
  description: string
  goal: string
  service_scope?: string
}

export interface AgentBotDialogsProps {
  isDeleteConfirmModalOpen: boolean
  activeBot: BotSummary | null | undefined
  isDeletingBot: boolean
  deleteConfirmInput: string
  setDeleteConfirmInput: (value: string) => void
  onCloseDeleteModal: () => void
  onConfirmDeleteActiveBot: () => void

  isCreateBotModalOpen: boolean
  isCreatingBot: boolean
  createProgressStage: number
  newBotData: NewBotFormData
  setNewBotData: React.Dispatch<React.SetStateAction<NewBotFormData>>
  userSelectedAvatar: boolean
  setUserSelectedAvatar: (value: boolean) => void
  selectedTemplateId: string | null
  setSelectedTemplateId: (value: string | null) => void
  avatarPresets: string[]
  botTemplates: BotTemplateOption[]
  totalApisCount: number
  availableServices: CloudService[]
  inferAvatarFromText: (text: string) => string
  onCloseCreateModal: () => void
  onCreateBot: () => void
}

export const AgentBotDialogs: React.FC<AgentBotDialogsProps> = ({
  isDeleteConfirmModalOpen,
  activeBot,
  isDeletingBot,
  deleteConfirmInput,
  setDeleteConfirmInput,
  onCloseDeleteModal,
  onConfirmDeleteActiveBot,
  isCreateBotModalOpen,
  isCreatingBot,
  createProgressStage,
  newBotData,
  setNewBotData,
  userSelectedAvatar,
  setUserSelectedAvatar,
  selectedTemplateId,
  setSelectedTemplateId,
  avatarPresets,
  botTemplates,
  totalApisCount,
  availableServices,
  inferAvatarFromText,
  onCloseCreateModal,
  onCreateBot,
}) => {
  return (
    <>
      {isDeleteConfirmModalOpen && activeBot && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/60 backdrop-blur-xs animate-in fade-in duration-150"
          onClick={() => {
            if (!isDeletingBot) onCloseDeleteModal()
          }}
        >
          <div
            className="bg-white dark:bg-slate-900 border border-rose-200 dark:border-rose-900/60 rounded-3xl w-full max-w-md shadow-2xl p-6 space-y-4"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-start gap-3.5 border-b border-slate-100 dark:border-slate-800 pb-4">
              <div className="w-11 h-11 rounded-2xl bg-rose-50 dark:bg-rose-950/60 border border-rose-200/80 dark:border-rose-900 flex items-center justify-center shrink-0">
                <Trash2 className="w-5 h-5 text-rose-600" />
              </div>
              <div>
                <h3 className="text-sm font-bold text-slate-900 dark:text-slate-100">二次确认：彻底删除智能体</h3>
                <p className="text-[11px] text-rose-500 font-semibold mt-0.5">⚠️ 高危不可逆操作：数据将从磁盘彻底抹除</p>
              </div>
            </div>

            <div className="text-xs text-slate-600 dark:text-slate-300 space-y-2 bg-slate-50 dark:bg-slate-950/50 p-3.5 rounded-2xl border border-slate-200/80 dark:border-slate-800/80 leading-relaxed">
              <p className="font-semibold text-slate-800 dark:text-slate-100">
                确定要删除智能体「<span className="text-rose-600 dark:text-rose-400">{activeBot.name}</span>」吗？
              </p>
              <p className="text-[11px] text-slate-500 dark:text-slate-400">
                执行后系统将严格清理并彻底抹除以下全部数据：
              </p>
              <ul className="text-[11px] text-slate-500 dark:text-slate-400 list-disc list-inside space-y-1 pl-1">
                <li>智能体人设身份与配置文件 (<code className="text-slate-600 dark:text-slate-300">config.json</code>)</li>
                <li>该智能体积累的全部长期事实记忆 (<code className="text-slate-600 dark:text-slate-300">memory.json</code>)</li>
                <li>该智能体自主沉淀的全部 Python 专属技能代码 (<code className="text-slate-600 dark:text-slate-300">skills/*.py</code>)</li>
                <li>全部历史对话记录与分析执行轨迹 (<code className="text-slate-600 dark:text-slate-300">history.json</code>)</li>
                <li>立即中断并终止后台运行中的所有会话任务与沙箱</li>
              </ul>
            </div>

            <div className="space-y-1.5">
              <label className="text-[11px] text-slate-600 dark:text-slate-400 font-medium">
                请输入智能体名称「<span className="text-slate-900 dark:text-slate-100 font-bold select-all">{activeBot.name}</span>」以完成二次确认：
              </label>
              <input
                type="text"
                value={deleteConfirmInput}
                onChange={(e) => setDeleteConfirmInput(e.target.value)}
                placeholder={`输入「${activeBot.name}」确认删除`}
                className="w-full text-xs px-3.5 py-2.5 rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 focus:outline-hidden focus:border-rose-500 dark:focus:border-rose-500 focus:ring-2 focus:ring-rose-500/10 text-slate-800 dark:text-slate-100"
                autoFocus
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && deleteConfirmInput.trim() === activeBot.name.trim() && !isDeletingBot) {
                    onConfirmDeleteActiveBot()
                  }
                }}
              />
            </div>

            <div className="flex justify-end gap-2 pt-2 border-t border-slate-100 dark:border-slate-800">
              <Button variant="outline" size="sm" disabled={isDeletingBot} onClick={onCloseDeleteModal} className="text-xs">
                取消
              </Button>
              <Button
                variant="destructive"
                size="sm"
                disabled={deleteConfirmInput.trim() !== activeBot.name.trim() || isDeletingBot}
                onClick={onConfirmDeleteActiveBot}
                className="bg-rose-600 hover:bg-rose-500 text-white text-xs font-semibold shadow-xs disabled:opacity-40"
              >
                {isDeletingBot ? (
                  <div className="flex items-center gap-1.5">
                    <RefreshCw className="h-3 w-3 animate-spin" />
                    <span>正在彻底清理...</span>
                  </div>
                ) : (
                  '我已了解后果，确认彻底删除'
                )}
              </Button>
            </div>
          </div>
        </div>
      )}

      {isCreateBotModalOpen && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/60 backdrop-blur-xs p-4"
          onClick={() => {
            if (!isCreatingBot) onCloseCreateModal()
          }}
        >
          <div
            className="w-full max-w-lg bg-white dark:bg-slate-900 rounded-3xl border border-slate-200 dark:border-slate-800 p-4 sm:p-6 shadow-2xl space-y-4 max-h-[92vh] overflow-y-auto"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between">
              <h3 className="text-sm font-bold text-slate-900 dark:text-slate-100 flex items-center gap-2">
                <Bot className="h-4 w-4 text-blue-600" />
                <span>创建专属智能体</span>
              </h3>
              {!isCreatingBot && (
                <button
                  onClick={onCloseCreateModal}
                  className="text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 cursor-pointer p-1 rounded-lg hover:bg-slate-100 dark:hover:bg-slate-800 transition-colors"
                  title="关闭"
                >
                  <span className="text-lg leading-none">&times;</span>
                </button>
              )}
            </div>

            {isCreatingBot ? (
              <div className="py-4 flex flex-col items-center text-center space-y-5">
                <div className="relative">
                  <div className="w-20 h-20 rounded-full bg-linear-to-tr from-blue-500/20 via-indigo-500/20 to-purple-500/20 border-2 border-blue-500/40 flex items-center justify-center text-4xl shadow-lg relative z-10 animate-bounce duration-1000">
                    {newBotData.avatar || '🤖'}
                  </div>
                  <div className="absolute inset-0 rounded-full bg-blue-500/20 blur-xl animate-pulse" />
                </div>

                <div>
                  <h4 className="text-sm font-bold text-slate-900 dark:text-slate-100">
                    正在为您创建专属智能体「{newBotData.name}」
                  </h4>
                  <p className="text-xs text-slate-500 dark:text-slate-400 mt-1">
                    大模型正在自主生成系统人设、编排 REST 接口与沙箱策略
                  </p>
                </div>

                <div className="w-full bg-slate-50 dark:bg-slate-950/70 rounded-2xl border border-slate-200/80 dark:border-slate-800/80 p-4 space-y-3.5 text-left">
                  <div className="flex items-center gap-3">
                    <div className="shrink-0">
                      {createProgressStage > 1 ? (
                        <CheckCircle2 className="w-4 h-4 text-emerald-500" />
                      ) : createProgressStage === 1 ? (
                        <Loader2 className="w-4 h-4 text-blue-500 animate-spin" />
                      ) : (
                        <div className="w-4 h-4 rounded-full border border-slate-300 dark:border-slate-700" />
                      )}
                    </div>
                    <div className="flex-1 min-w-0">
                      <p className="text-xs font-semibold text-slate-800 dark:text-slate-200">
                        角色定位与人设提示词生成
                      </p>
                      <p className="text-[11px] text-slate-400">
                        {createProgressStage > 1 ? '人设定位与思维链逻辑已确立' : '正在分析业务目标并构建 System Prompt...'}
                      </p>
                    </div>
                  </div>

                  <div className="flex items-center gap-3">
                    <div className="shrink-0">
                      {createProgressStage > 2 ? (
                        <CheckCircle2 className="w-4 h-4 text-emerald-500" />
                      ) : createProgressStage === 2 ? (
                        <Loader2 className="w-4 h-4 text-blue-500 animate-spin" />
                      ) : (
                        <div className="w-4 h-4 rounded-full border border-slate-300 dark:border-slate-700" />
                      )}
                    </div>
                    <div className="flex-1 min-w-0">
                      <p className="text-xs font-semibold text-slate-800 dark:text-slate-200">
                        {newBotData.service_scope === 'none'
                          ? '通用对话与知识/记忆能力装配'
                          : `多协议全量业务接口权限绑定 (${totalApisCount} APIs)`}
                      </p>
                      <p className="text-[11px] text-slate-400">
                        {createProgressStage > 2
                          ? '能力边界与上下文装配完成'
                          : newBotData.service_scope === 'none'
                          ? '正在装配轻量对话、记忆与文档工具链...'
                          : '正在装配多云 API 工具链与调用准则...'}
                      </p>
                    </div>
                  </div>

                  <div className="flex items-center gap-3">
                    <div className="shrink-0">
                      {createProgressStage >= 4 ? (
                        <CheckCircle2 className="w-4 h-4 text-emerald-500" />
                      ) : createProgressStage === 3 ? (
                        <Loader2 className="w-4 h-4 text-blue-500 animate-spin" />
                      ) : (
                        <div className="w-4 h-4 rounded-full border border-slate-300 dark:border-slate-700" />
                      )}
                    </div>
                    <div className="flex-1 min-w-0">
                      <p className="text-xs font-semibold text-slate-800 dark:text-slate-200">
                        专属工作空间与执行引擎注册
                      </p>
                      <p className="text-[11px] text-slate-400">
                        {createProgressStage >= 4 ? '智能体引擎就绪，正在接入控制台...' : '正在初始化记忆体与 Python 执行上下文...'}
                      </p>
                    </div>
                  </div>
                </div>

                <div className="w-full space-y-2">
                  <div className="h-1.5 w-full bg-slate-100 dark:bg-slate-800 rounded-full overflow-hidden">
                    <div
                      className="h-full bg-linear-to-r from-blue-600 to-indigo-600 transition-all duration-500 rounded-full"
                      style={{
                        width:
                          createProgressStage === 1
                            ? '35%'
                            : createProgressStage === 2
                            ? '70%'
                            : createProgressStage === 3
                            ? '90%'
                            : '100%',
                      }}
                    />
                  </div>
                  <div className="flex items-center justify-center gap-1.5 text-[11px] text-amber-600 dark:text-amber-400 font-medium pt-1">
                    <Lock className="w-3.5 h-3.5" />
                    <span>智能体正在自主构建中，请勿关闭或刷新窗口</span>
                  </div>
                </div>
              </div>
            ) : (
              <div className="space-y-4 text-xs">
                <div className="flex flex-col items-center text-center">
                  <div className="relative group">
                    <div className="w-20 h-20 rounded-full bg-linear-to-b from-blue-500/10 to-indigo-500/10 dark:from-blue-900/30 dark:to-indigo-900/30 border-2 border-blue-500/30 dark:border-blue-500/40 flex items-center justify-center text-4xl shadow-md transition-all group-hover:scale-105">
                      {newBotData.avatar || '🤖'}
                    </div>
                    <div className="absolute -bottom-1 -right-1 bg-white dark:bg-slate-800 border border-slate-200 dark:border-slate-700 rounded-full p-1 shadow-xs text-slate-500">
                      <Sparkles className="w-3.5 h-3.5 text-amber-500" />
                    </div>
                  </div>
                  <p className="text-[11px] text-slate-400 dark:text-slate-500 mt-2 font-medium">选择智能体头像</p>

                  <div className="flex items-center justify-center gap-1.5 flex-wrap max-w-xs mx-auto mt-2 p-1.5 bg-slate-50 dark:bg-slate-950/60 rounded-2xl border border-slate-200/60 dark:border-slate-800/60">
                    {avatarPresets.map((emoji) => (
                      <button
                        key={emoji}
                        type="button"
                        onClick={() => {
                          setNewBotData((prev) => ({ ...prev, avatar: emoji }))
                          setUserSelectedAvatar(true)
                        }}
                        className={`w-7 h-7 rounded-lg flex items-center justify-center text-base transition-all cursor-pointer ${
                          newBotData.avatar === emoji
                            ? 'bg-white dark:bg-slate-800 ring-2 ring-blue-500 scale-110 shadow-xs'
                            : 'hover:bg-white/80 dark:hover:bg-slate-800/80 opacity-75 hover:opacity-100'
                        }`}
                        title={`选择 ${emoji}`}
                      >
                        {emoji}
                      </button>
                    ))}
                  </div>
                </div>

                {botTemplates.length > 0 && (
                  <div className="space-y-1.5 text-left">
                    <div className="flex items-center justify-between">
                      <label className="text-xs font-semibold text-slate-700 dark:text-slate-300 flex items-center gap-1.5">
                        <Sparkles className="w-3.5 h-3.5 text-amber-500" />
                        <span>预设业务角色（一键套用）</span>
                      </label>
                      {selectedTemplateId && (
                        <button
                          type="button"
                          onClick={() => {
                            setSelectedTemplateId(null)
                            setNewBotData({ name: '', goal: '', avatar: '🤖', service_scope: 'auto' })
                            setUserSelectedAvatar(false)
                          }}
                          className="text-[11px] text-blue-600 dark:text-blue-400 hover:underline cursor-pointer"
                        >
                          重置表单
                        </button>
                      )}
                    </div>
                    <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
                      {botTemplates.map((tmpl) => {
                        const isSelected = selectedTemplateId === tmpl.id
                        return (
                          <button
                            key={tmpl.id}
                            type="button"
                            onClick={() => {
                              setSelectedTemplateId(tmpl.id)
                              setNewBotData({
                                name: tmpl.name,
                                goal: tmpl.goal,
                                avatar: tmpl.avatar,
                                service_scope: (tmpl.service_scope as 'auto' | 'none' | 'all') || 'all',
                              })
                              setUserSelectedAvatar(true)
                            }}
                            className={`flex flex-col items-start text-left p-2.5 rounded-2xl border transition-all cursor-pointer relative group ${
                              isSelected
                                ? 'bg-blue-50/90 dark:bg-blue-950/50 border-blue-500 ring-2 ring-blue-500/20 shadow-xs'
                                : 'bg-slate-50/80 dark:bg-slate-950/60 border-slate-200/80 dark:border-slate-800/80 hover:border-blue-400 dark:hover:border-blue-600 hover:bg-slate-100/50'
                            }`}
                          >
                            <div className="flex items-center gap-1.5 w-full">
                              <span className="text-xl leading-none">{tmpl.avatar}</span>
                              <span className="text-xs font-bold text-slate-900 dark:text-slate-100 truncate">
                                {tmpl.name}
                              </span>
                            </div>
                            <p className="text-[11px] text-slate-500 dark:text-slate-400 line-clamp-2 mt-1 leading-tight">
                              {tmpl.description}
                            </p>
                          </button>
                        )
                      })}
                    </div>
                  </div>
                )}

                <div className="space-y-1">
                  <label className="block text-xs font-semibold text-slate-700 dark:text-slate-300">
                    智能体名称 <span className="text-rose-500">*</span>
                  </label>
                  <input
                    type="text"
                    value={newBotData.name}
                    onChange={(e) => {
                      const val = e.target.value
                      let avatar = newBotData.avatar
                      if (!userSelectedAvatar) {
                        avatar = inferAvatarFromText(`${val} ${newBotData.goal}`)
                      }
                      setNewBotData({ ...newBotData, name: val, avatar })
                    }}
                    placeholder="如: 社群风控官、IM巡检专家、测试小管家"
                    className="w-full px-3.5 py-2.5 rounded-xl bg-slate-50 dark:bg-slate-950 border border-slate-200 dark:border-slate-800 text-xs font-medium focus:border-blue-500 focus:outline-hidden"
                  />
                </div>

                <div className="space-y-1">
                  <label className="block text-xs font-semibold text-slate-700 dark:text-slate-300">
                    职责与业务目标（希望它做什么）
                  </label>
                  <textarea
                    value={newBotData.goal}
                    onChange={(e) => {
                      const val = e.target.value
                      let avatar = newBotData.avatar
                      if (!userSelectedAvatar) {
                        avatar = inferAvatarFromText(`${newBotData.name} ${val}`)
                      }
                      setNewBotData({ ...newBotData, goal: val, avatar })
                    }}
                    placeholder="简要描述您希望它解决的场景，例如：'日常闲聊问答、文案润色' 或 '负责群聊发言巡检与告警'..."
                    rows={3}
                    className="w-full px-3.5 py-2.5 rounded-xl bg-slate-50 dark:bg-slate-950 border border-slate-200 dark:border-slate-800 text-xs leading-relaxed focus:border-blue-500 focus:outline-hidden resize-none"
                  />
                </div>

                <div className="space-y-1.5">
                  <label className="block text-xs font-semibold text-slate-700 dark:text-slate-300">
                    能力装配模式
                  </label>
                  <div className="grid grid-cols-3 gap-2">
                    {[
                      { id: 'auto', label: '自动判断', desc: '按名称与目标匹配' },
                      { id: 'none', label: '轻量对话', desc: '免挂业务API·省 Token' },
                      { id: 'all', label: '全量业务', desc: `挂载 ${totalApisCount} 项云与OpenAPI` },
                    ].map((opt) => {
                      const active = newBotData.service_scope === opt.id
                      return (
                        <button
                          key={opt.id}
                          type="button"
                          onClick={() => setNewBotData({ ...newBotData, service_scope: opt.id })}
                          className={`p-2 rounded-xl border text-left transition-all cursor-pointer ${
                            active
                              ? 'bg-blue-50 dark:bg-blue-950/50 border-blue-500 ring-1 ring-blue-500/30'
                              : 'bg-slate-50 dark:bg-slate-950 border-slate-200 dark:border-slate-800 hover:border-blue-300'
                          }`}
                        >
                          <div className="text-[11px] font-bold text-slate-800 dark:text-slate-100">{opt.label}</div>
                          <div className="text-[10px] text-slate-500 dark:text-slate-400 mt-0.5 truncate">{opt.desc}</div>
                        </button>
                      )
                    })}
                  </div>
                  <div className="flex items-center gap-2 pt-1">
                    <span className="text-[11px] text-slate-500 dark:text-slate-400 shrink-0">或限定单一业务域:</span>
                    <select
                      value={['auto', 'none', 'all'].includes(newBotData.service_scope) ? '' : newBotData.service_scope}
                      onChange={(e) => {
                        const val = e.target.value
                        setNewBotData({ ...newBotData, service_scope: val || 'auto' })
                      }}
                      className="flex-1 px-2.5 py-1.5 rounded-lg bg-slate-50 dark:bg-slate-950 border border-slate-200 dark:border-slate-800 text-[11px] text-slate-700 dark:text-slate-300"
                    >
                      <option value="">不限定单一域（按上方卡片选择）</option>
                      {availableServices.map((svc) => (
                        <option key={svc.id} value={svc.id.toLowerCase()}>
                          [{getServiceProtocolMeta(svc).label}] {svc.name} ({svc.id} · {svc.api_count ?? 0} 项)
                        </option>
                      ))}
                    </select>
                  </div>
                  <p className="text-[11px] text-slate-400 dark:text-slate-500 pt-0.5">
                    {newBotData.service_scope === 'none'
                      ? '💬 轻量对话模式：聚焦自然对话、记忆与文档知识库，跳过业务 API 说明与沙箱开销。'
                      : newBotData.service_scope === 'all'
                      ? '☁️ 全量业务模式：自动挂载全部腾讯云与已导入 OpenAPI 业务接口及 Python 沙箱。'
                      : newBotData.service_scope === 'auto'
                      ? '💡 自动判断：闲聊/通用写作类自动启用轻量模式；业务与运维类自动挂载接口与沙箱。'
                      : `🔌 指定业务域 (${newBotData.service_scope})：仅向该智能体开放所属服务接口，安全隔离更精准。`}
                  </p>
                </div>

                <div className="flex justify-end gap-2 pt-3 border-t border-slate-100 dark:border-slate-800">
                  <Button variant="outline" size="sm" onClick={onCloseCreateModal}>
                    取消
                  </Button>
                  <Button
                    size="sm"
                    onClick={onCreateBot}
                    disabled={!newBotData.name.trim()}
                    className="bg-linear-to-r from-blue-600 to-indigo-600 hover:from-blue-500 hover:to-indigo-500 text-white font-semibold shadow-xs disabled:opacity-40"
                  >
                    🚀 一键智能创建
                  </Button>
                </div>
              </div>
            )}
          </div>
        </div>
      )}
    </>
  )
}
