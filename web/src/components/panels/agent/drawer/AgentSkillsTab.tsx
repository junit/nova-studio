import React from 'react'
import { Trash2 } from 'lucide-react'
import { ScriptSkillItem } from './types'

interface AgentSkillsTabProps {
  scriptSkills: ScriptSkillItem[]
  isPublicBot?: boolean
  onInspectScriptSkill: (skill: ScriptSkillItem) => void
  onDeleteScriptSkill: (skillName: string) => void
  onRunScriptSkill: (skillName: string) => void
  onCreateScriptSkill: () => void
  onEditScriptSkill: (skill: ScriptSkillItem) => void
  onPackageDraft: (skill: ScriptSkillItem) => void
  botId: string
  refreshKey?: number
  onOpenPackages: (packageId?: string) => void
}

export const AgentSkillsTab: React.FC<AgentSkillsTabProps> = ({
  scriptSkills,
  isPublicBot = false,
  onInspectScriptSkill,
  onDeleteScriptSkill,
  onRunScriptSkill,
  onCreateScriptSkill,
  onEditScriptSkill, onPackageDraft, onOpenPackages,
}) => {
  return (
    <div className="space-y-3">
      <h3 className="text-sm font-semibold">专属脚本技能</h3>
      <div className="flex items-start justify-between gap-3 text-xs text-slate-500">
        <p>{isPublicBot ? '我的脚本技能仅当前用户可见，保存时会检查语法与完整性。' : '保存可复用的 Python 自动化脚本，可随时编辑或直接运行。'}</p>
        <button type="button" onClick={onCreateScriptSkill} className="shrink-0 text-blue-600 hover:underline cursor-pointer">新建脚本技能</button>
      </div>

      {(!scriptSkills || scriptSkills.length === 0) ? (
        <div className="text-center py-8 text-slate-400 text-xs">
          当前助手还没有专属脚本。<br />
          可以手动新建，或在对话中把常用流程保存为脚本。
        </div>
      ) : (
        scriptSkills.map((s: ScriptSkillItem) => (
          <div
            key={s.name}
            className="p-3 rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 shadow-2xs relative group"
          >
            <div className="flex items-center justify-between gap-1 mb-1">
              <span className="font-bold font-mono text-blue-600 dark:text-blue-400 text-xs">
                {s.name}
              </span>
              <div className="flex items-center gap-1">
                <button
                  type="button"
                  onClick={() => onDeleteScriptSkill(s.name)}
                  className="text-slate-400 hover:text-rose-500 p-0.5 rounded cursor-pointer"
                  title="删除脚本"
                  aria-label="删除技能"
                >
                  <Trash2 className="h-3 w-3" />
                </button>
              </div>
            </div>
            <p className="text-slate-600 dark:text-slate-400 text-[11px] line-clamp-2 mb-2">
              {s.description || '无详细描述'}
            </p>
            <div className="flex items-center justify-between text-[10px] text-slate-400">
              <span>创建: {s.created_at?.slice(0, 10)}</span>
              <div className="flex items-center gap-1.5">
                <button type="button" className="text-blue-600 hover:underline cursor-pointer" onClick={() => onEditScriptSkill(s)}>编辑</button>
                <button type="button" className="text-blue-600 hover:underline cursor-pointer" onClick={() => onPackageDraft(s)}>生成技能包草稿</button>
                <button
                  type="button"
                  onClick={() => onInspectScriptSkill(s)}
                  className="px-1.5 py-0.5 rounded border border-slate-200 dark:border-slate-700 text-slate-600 dark:text-slate-300 hover:bg-slate-50 dark:hover:bg-slate-800 text-[10px] cursor-pointer"
                >
                  源码
                </button>
                <button
                  type="button"
                  onClick={() => onRunScriptSkill(s.name)}
                  className="px-2 py-0.5 rounded bg-blue-50 dark:bg-blue-950 text-blue-600 dark:text-blue-400 hover:bg-blue-100 font-semibold cursor-pointer text-[10px]"
                >
                  聊天运行
                </button>
              </div>
            </div>
          </div>
        ))
      )}
      <div className="flex flex-wrap items-center justify-between gap-2 border-t border-slate-100 pt-3 text-[11px] text-slate-500 dark:border-slate-800 dark:text-slate-400">
        <span>MCP 服务与标准技能包请在上方「MCP 与技能包」中统一管理。</span>
        <button type="button" className="text-blue-600 hover:underline cursor-pointer" onClick={() => onOpenPackages()}>
          管理技能包 →
        </button>
      </div>
    </div>
  )
}
