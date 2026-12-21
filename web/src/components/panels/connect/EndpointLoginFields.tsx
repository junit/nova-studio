import React from 'react'
import { Input } from '@/components/ui/input'
import type { EndpointLoginDraft } from './types'

export const EndpointLoginFields: React.FC<{
  value: EndpointLoginDraft
  onChange: (next: EndpointLoginDraft) => void
  isEditing?: boolean
}> = ({ value, onChange, isEditing }) => (
  <div className="grid grid-cols-1 sm:grid-cols-2 gap-2 rounded-xl bg-slate-50 dark:bg-slate-950/60 p-3 border border-slate-200 dark:border-slate-800">
    <Input
      value={value.tokenUrl}
      onChange={(e) => onChange({ ...value, tokenUrl: e.target.value })}
      placeholder="登录接口完整地址（如 https://erp.internal/api/auth/login）"
      className="h-8 text-xs font-mono sm:col-span-2"
    />
    <Input
      value={value.username}
      onChange={(e) => onChange({ ...value, username: e.target.value })}
      placeholder={isEditing ? '登录账号（留空保留原账号）' : '登录账号 (username)'}
      className="h-8 text-xs font-mono"
    />
    <Input
      type="password"
      value={value.password}
      onChange={(e) => onChange({ ...value, password: e.target.value })}
      placeholder={isEditing ? '登录密码（留空保留原密码）' : '登录密码 (password)'}
      className="h-8 text-xs font-mono"
    />
    <Input
      value={value.usernameParam}
      onChange={(e) => onChange({ ...value, usernameParam: e.target.value })}
      placeholder="账号字段名 (默认 username)"
      className="h-8 text-xs font-mono"
    />
    <Input
      value={value.passwordParam}
      onChange={(e) => onChange({ ...value, passwordParam: e.target.value })}
      placeholder="密码字段名 (默认 password)"
      className="h-8 text-xs font-mono"
    />
    <select
      value={value.sendAs}
      onChange={(e) => onChange({ ...value, sendAs: e.target.value as 'json' | 'form' })}
      className="h-8 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 text-xs"
    >
      <option value="json">登录参数格式：JSON Body</option>
      <option value="form">登录参数格式：Form 表单</option>
    </select>
    <Input
      value={value.extraParamsJson}
      onChange={(e) => onChange({ ...value, extraParamsJson: e.target.value })}
      placeholder='附加登录字段 JSON（可选，如 {"tenantCode":"t1"}）'
      className="h-8 text-xs font-mono"
    />
    <select
      value={value.tokenSource}
      onChange={(e) => onChange({ ...value, tokenSource: e.target.value as 'json' | 'header' | 'cookie' })}
      className="h-8 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 text-xs"
    >
      <option value="json">从响应 JSON 取票</option>
      <option value="header">从响应 Header 取票</option>
      <option value="cookie">从响应 Set-Cookie 取 Session</option>
    </select>
    {value.tokenSource === 'json' ? (
      <Input
        value={value.tokenPath}
        onChange={(e) => onChange({ ...value, tokenPath: e.target.value })}
        placeholder="Token JSON 路径 (如 data.token / token)"
        className="h-8 text-xs font-mono"
      />
    ) : value.tokenSource === 'header' ? (
      <Input
        value={value.tokenRespHeader}
        onChange={(e) => onChange({ ...value, tokenRespHeader: e.target.value })}
        placeholder="响应头字段名 (如 X-Auth-Token / Authorization)"
        className="h-8 text-xs font-mono"
      />
    ) : (
      <Input
        value={value.tokenRespCookie}
        onChange={(e) => onChange({ ...value, tokenRespCookie: e.target.value, cookieName: e.target.value })}
        placeholder="Cookie 名 (如 JSESSIONID，留空取全部)"
        className="h-8 text-xs font-mono"
      />
    )}
    <select
      value={value.tokenIn}
      onChange={(e) => onChange({ ...value, tokenIn: e.target.value as 'header' | 'cookie' | 'query' })}
      className="h-8 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 text-xs"
    >
      <option value="header">后续接口放到请求 Header</option>
      <option value="cookie">后续接口放到请求 Cookie</option>
      <option value="query">后续接口放到 URL Query</option>
    </select>
    {value.tokenIn === 'header' ? (
      <div className="grid grid-cols-2 gap-1.5">
        <Input
          value={value.tokenHeader}
          onChange={(e) => onChange({ ...value, tokenHeader: e.target.value })}
          placeholder="Header 名 (如 Authorization / X-Token)"
          className="h-8 text-xs font-mono"
        />
        <Input
          value={value.tokenPrefix}
          onChange={(e) => onChange({ ...value, tokenPrefix: e.target.value })}
          placeholder='前缀 ("Bearer " 或留空无前缀)'
          className="h-8 text-xs font-mono"
        />
      </div>
    ) : value.tokenIn === 'cookie' ? (
      <Input
        value={value.cookieName}
        onChange={(e) => onChange({ ...value, cookieName: e.target.value })}
        placeholder="Cookie 名 (如 JSESSIONID)"
        className="h-8 text-xs font-mono"
      />
    ) : (
      <Input
        value={value.tokenParam}
        onChange={(e) => onChange({ ...value, tokenParam: e.target.value })}
        placeholder="Query 参数名 (如 token)"
        className="h-8 text-xs font-mono"
      />
    )}
  </div>
)
