import React, { useState } from 'react'
import {
  AlertTriangle,
  ArrowRight,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Cloud,
  Download,
  Key,
  Loader2,
  Sparkles,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Badge } from '@/components/ui/badge'
import { Card, CardHeader, CardTitle, CardDescription, CardContent } from '@/components/ui/card'
import type { UnifiedProviderProfile } from '@/stores/apiStore'
import { buildProviderProfilePayload } from './authDraft'
import type { AliyunPreset, ServicePresetTemplate } from './types'

interface CloudPresetWizardProps {
  aliyunPresets: AliyunPreset[]
  servicePresets: ServicePresetTemplate[]
  profiles?: UnifiedProviderProfile[]
  onProfilesChanged?: () => Promise<void>
  onApplyPreset: (preset: ServicePresetTemplate) => void
  onCompleted: (serviceId?: string) => Promise<void>
  setFeedback: (fb: { type: 'success' | 'error'; message: string } | null) => void
  showToast: (t: { type: 'success' | 'info' | 'warning' | 'error'; message: string }) => void
}

export const CloudPresetWizard: React.FC<CloudPresetWizardProps> = ({
  aliyunPresets,
  servicePresets,
  profiles = [],
  onProfilesChanged,
  onApplyPreset,
  onCompleted,
  setFeedback,
  showToast,
}) => {
  const [cloudProduct, setCloudProduct] = useState('Ecs')
  const [cloudVersion, setCloudVersion] = useState('2014-05-26')
  const [cloudServiceId, setCloudServiceId] = useState('ecs')
  const [cloudName, setCloudName] = useState('阿里云 ECS 云服务器')
  const [cloudEndpoint, setCloudEndpoint] = useState('ecs.cn-hangzhou.aliyuncs.com')
  const [showCloudAdvanced, setShowCloudAdvanced] = useState(false)
  const [offlineMetaJson, setOfflineMetaJson] = useState('')
  const [isImportingCloud, setIsImportingCloud] = useState(false)

  const aliyunProfiles = profiles.filter((p) => p.provider === 'alibaba_cloud' && p.has_credentials)
  const [showInlineAliyunKey, setShowInlineAliyunKey] = useState(false)
  const [akName, setAkName] = useState('阿里云默认凭据')
  const [akId, setAkId] = useState('')
  const [akSecret, setAkSecret] = useState('')
  const [savingAk, setSavingAk] = useState(false)

  const handleSaveInlineAliyunKey = async () => {
    if (!akId.trim() || !akSecret.trim()) {
      setFeedback({ type: 'error', message: '请填写阿里云 AccessKey ID 与 AccessKey Secret' })
      return
    }
    setSavingAk(true)
    setFeedback(null)
    try {
      const payload = buildProviderProfilePayload({
        editingProfileId: '',
        provider: 'alibaba_cloud',
        name: akName.trim() || '阿里云默认凭据',
        tag: 'PROD',
        region: 'cn-hangzhou',
        endpoint: '',
        accessKeyId: akId.trim(),
        accessKeySecret: akSecret.trim(),
        securityToken: '',
        awsServiceName: 'sts',
        gcpClientEmail: '',
        gcpPrivateKey: '',
        gcpScope: '',
        gcpProjectId: '',
        azureTenantId: '',
        azureClientId: '',
        azureClientSecret: '',
        azureScope: '',
        azureSubscriptionId: '',
        azureApiVersion: '',
      })
      const res = await fetch('/api/protocols/provider-profiles', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      })
      const json = await res.json().catch(() => ({}))
      if (!res.ok || json.status === 'error') {
        throw new Error(json.detail || '保存阿里云凭据失败')
      }
      setAkId('')
      setAkSecret('')
      setShowInlineAliyunKey(false)
      showToast({ type: 'success', message: '阿里云共享凭据已保存并启用' })
      setFeedback({ type: 'success', message: '已保存阿里云 AccessKey，接入后的阿里云产品会自动共用。' })
      await onProfilesChanged?.()
    } catch (err: any) {
      setFeedback({ type: 'error', message: err?.message || '保存阿里云凭据失败' })
    } finally {
      setSavingAk(false)
    }
  }

  const handleImportCloudProduct = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!cloudProduct.trim()) {
      setFeedback({ type: 'error', message: '请先选择或填写产品代号（如 Ecs）' })
      return
    }
    setIsImportingCloud(true)
    setFeedback(null)
    try {
      let metaContent = ''
      if (showCloudAdvanced && offlineMetaJson.trim()) {
        JSON.parse(offlineMetaJson)
        metaContent = offlineMetaJson.trim()
      }
      const res = await fetch('/api/protocols/aliyun/products/import', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          product: cloudProduct.trim(),
          version: cloudVersion.trim(),
          service_id: cloudServiceId.trim(),
          name: cloudName.trim(),
          endpoint: cloudEndpoint.trim(),
          meta_content: metaContent,
        }),
      })
      const json = await res.json().catch(() => ({}))
      if (!res.ok || json.status !== 'success') throw new Error(json.detail || '接入公有云产品失败')
      const d = json.data || {}
      setFeedback({
        type: 'success',
        message: `已接入「${d.name || cloudName}」(${d.api_count || 0} 个接口)，现在就可以在调试台使用`,
      })
      showToast({ type: 'success', message: `已接入 ${d.name || cloudName}` })
      await onCompleted(d.service_id)
    } catch (err: any) {
      setFeedback({ type: 'error', message: err?.message || '接入公有云产品失败' })
    } finally {
      setIsImportingCloud(false)
    }
  }

  return (
    <div className="space-y-4">
      {servicePresets.length > 0 && (
        <Card className="border-slate-200/80 dark:border-slate-800">
          <CardHeader className="pb-3">
            <CardTitle className="text-sm font-bold flex items-center gap-2">
              <Sparkles className="h-4 w-4 text-emerald-600 dark:text-emerald-400" />
              常用 SaaS 与多云开箱即选模板
            </CardTitle>
            <CardDescription className="text-xs">
              点选企业微信、飞书、钉钉、AWS、GCP 或 Azure 预设模板，自动填好地址、换票规则与常用接口，只需补上密钥即可保存使用。
            </CardDescription>
          </CardHeader>
          <CardContent>
            <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-2.5">
              {servicePresets.map((tpl) => (
                <button
                  key={tpl.preset_id}
                  type="button"
                  onClick={() => onApplyPreset(tpl)}
                  className="group text-left rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 hover:border-emerald-500 hover:bg-emerald-50/40 dark:hover:bg-emerald-950/20 p-3 transition-colors cursor-pointer"
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-xs font-bold text-slate-900 dark:text-slate-100">{tpl.name}</span>
                    <div className="flex items-center gap-1">
                      <Badge variant="outline" className="text-[9px] uppercase">
                        {tpl.category === 'saas' ? 'SaaS' : '多云'}
                      </Badge>
                      <ArrowRight className="h-3.5 w-3.5 text-slate-400 group-hover:text-emerald-600 transition-colors" />
                    </div>
                  </div>
                  <p className="text-[11px] text-slate-500 dark:text-slate-400 mt-1 line-clamp-2">
                    {tpl.description}
                  </p>
                  <div className="mt-2 text-[10px] font-mono text-slate-400">
                    预置 {tpl.endpoints.length} 个常用接口
                  </div>
                </button>
              ))}
            </div>
          </CardContent>
        </Card>
      )}

      <Card className="border-slate-200/80 dark:border-slate-800">
        <CardHeader className="pb-3">
          <CardTitle className="text-sm font-bold flex items-center gap-2">
            <Cloud className="h-4 w-4 text-orange-500" />
            接入常用阿里云产品（点一下即可自动填充）
          </CardTitle>
          <CardDescription className="text-xs">
            支持在此直接保存阿里云 AccessKey，之后接入的阿里云服务会自动共用凭据。
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          {aliyunProfiles.length > 0 ? (
            <div className="space-y-2 rounded-xl border border-emerald-200/80 bg-emerald-50/70 px-3 py-2 text-xs dark:border-emerald-900/60 dark:bg-emerald-950/30">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2 text-emerald-800 dark:text-emerald-200">
                  <CheckCircle2 className="h-4 w-4 shrink-0 text-emerald-600 dark:text-emerald-400" />
                  <span>
                    已就绪阿里云共享凭据：<strong>{(aliyunProfiles.find((p) => p.is_active) || aliyunProfiles[0]).name}</strong>
                    {aliyunProfiles.length > 1 ? ` 等 ${aliyunProfiles.length} 组` : ''}，接入后自动共用
                  </span>
                </div>
                <button
                  type="button"
                  onClick={() => setShowInlineAliyunKey((v) => !v)}
                  className="text-[11px] font-semibold text-emerald-700 hover:underline dark:text-emerald-300 cursor-pointer"
                >
                  {showInlineAliyunKey ? '收起' : '新增凭据'}
                </button>
              </div>
              {showInlineAliyunKey && (
                <div className="grid grid-cols-1 sm:grid-cols-4 gap-2 pt-2 border-t border-emerald-200/70 dark:border-emerald-900/60">
                  <Input
                    value={akName}
                    onChange={(e) => setAkName(e.target.value)}
                    placeholder="凭据名称"
                    className="h-8 text-xs bg-white dark:bg-slate-900"
                  />
                  <Input
                    value={akId}
                    onChange={(e) => setAkId(e.target.value)}
                    placeholder="AccessKey ID"
                    className="h-8 text-xs font-mono bg-white dark:bg-slate-900"
                  />
                  <Input
                    type="password"
                    value={akSecret}
                    onChange={(e) => setAkSecret(e.target.value)}
                    placeholder="AccessKey Secret"
                    className="h-8 text-xs font-mono bg-white dark:bg-slate-900"
                  />
                  <Button
                    type="button"
                    size="sm"
                    disabled={savingAk || !akId.trim() || !akSecret.trim()}
                    onClick={() => void handleSaveInlineAliyunKey()}
                    className="h-8 text-xs gap-1 bg-emerald-600 hover:bg-emerald-500 text-white cursor-pointer"
                  >
                    {savingAk ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Key className="h-3.5 w-3.5" />}
                    <span>保存并启用凭据</span>
                  </Button>
                </div>
              )}
            </div>
          ) : (
            <div className="space-y-2.5 rounded-xl border border-amber-200/90 bg-amber-50/70 p-3 text-xs dark:border-amber-900/60 dark:bg-amber-950/30">
              <div className="flex items-center gap-2 text-amber-900 dark:text-amber-200">
                <AlertTriangle className="h-4 w-4 shrink-0 text-amber-600 dark:text-amber-400" />
                <span>尚未配置阿里云 AccessKey，可直接在此保存，无需跳转：</span>
              </div>
              <div className="grid grid-cols-1 sm:grid-cols-4 gap-2">
                <Input
                  value={akName}
                  onChange={(e) => setAkName(e.target.value)}
                  placeholder="凭据名称（默认：阿里云默认凭据）"
                  className="h-8 text-xs bg-white dark:bg-slate-900"
                />
                <Input
                  value={akId}
                  onChange={(e) => setAkId(e.target.value)}
                  placeholder="AccessKey ID"
                  className="h-8 text-xs font-mono bg-white dark:bg-slate-900"
                />
                <Input
                  type="password"
                  value={akSecret}
                  onChange={(e) => setAkSecret(e.target.value)}
                  placeholder="AccessKey Secret"
                  className="h-8 text-xs font-mono bg-white dark:bg-slate-900"
                />
                <Button
                  type="button"
                  size="sm"
                  disabled={savingAk || !akId.trim() || !akSecret.trim()}
                  onClick={() => void handleSaveInlineAliyunKey()}
                  className="h-8 text-xs gap-1 bg-amber-600 hover:bg-amber-500 text-white cursor-pointer"
                >
                  {savingAk ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Key className="h-3.5 w-3.5" />}
                  <span>保存并启用凭据</span>
                </Button>
              </div>
            </div>
          )}
          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-2.5">
            {aliyunPresets.map((preset) => {
              const selected = cloudProduct.toLowerCase() === preset.product.toLowerCase()
              return (
                <button
                  key={preset.product}
                  type="button"
                  onClick={() => {
                    setCloudProduct(preset.product)
                    setCloudVersion(preset.version)
                    setCloudServiceId(preset.service_id)
                    setCloudName(preset.name)
                    setCloudEndpoint(preset.endpoint)
                  }}
                  className={`text-left rounded-xl border p-3 transition-colors cursor-pointer ${
                    selected
                      ? 'border-orange-500 bg-orange-50/80 dark:bg-orange-950/40'
                      : 'border-slate-200 dark:border-slate-800 hover:bg-slate-50 dark:hover:bg-slate-800/60'
                  }`}
                >
                  <div className="flex items-center justify-between gap-1">
                    <span className="text-xs font-bold text-slate-900 dark:text-slate-100">{preset.name}</span>
                    <Badge variant="outline" className="text-[9px] font-mono uppercase">{preset.style}</Badge>
                  </div>
                  <p className="text-[11px] text-slate-500 dark:text-slate-400 mt-1 line-clamp-2">{preset.description}</p>
                </button>
              )
            })}
          </div>

          <form onSubmit={handleImportCloudProduct} className="space-y-3 border-t border-slate-100 dark:border-slate-800 pt-3">
            <div className="grid grid-cols-1 sm:grid-cols-3 gap-2.5">
              <div>
                <label className="text-[11px] font-medium text-slate-600 dark:text-slate-300 block mb-1">产品代号</label>
                <Input value={cloudProduct} onChange={(e) => setCloudProduct(e.target.value)} placeholder="Ecs / Cs / Rds" className="h-8 text-xs font-mono" />
              </div>
              <div>
                <label className="text-[11px] font-medium text-slate-600 dark:text-slate-300 block mb-1">显示名称</label>
                <Input value={cloudName} onChange={(e) => setCloudName(e.target.value)} placeholder="阿里云 ECS" className="h-8 text-xs" />
              </div>
              <div>
                <label className="text-[11px] font-medium text-slate-600 dark:text-slate-300 block mb-1">默认访问域名</label>
                <Input value={cloudEndpoint} onChange={(e) => setCloudEndpoint(e.target.value)} className="h-8 text-xs font-mono" />
              </div>
            </div>

            <button
              type="button"
              onClick={() => setShowCloudAdvanced(!showCloudAdvanced)}
              className="inline-flex items-center gap-1 text-[11px] text-slate-500 hover:text-slate-800 dark:hover:text-slate-200 cursor-pointer"
            >
              {showCloudAdvanced ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
              <span>高级设置（自定义版本 / 内网离线 JSON 导入）</span>
            </button>

            {showCloudAdvanced && (
              <div className="space-y-2.5 rounded-xl bg-slate-50 dark:bg-slate-950/60 p-3 border border-slate-200/80 dark:border-slate-800">
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
                  <div>
                    <label className="text-[11px] text-slate-500 block mb-1">API 版本号</label>
                    <Input value={cloudVersion} onChange={(e) => setCloudVersion(e.target.value)} className="h-8 text-xs font-mono" />
                  </div>
                  <div>
                    <label className="text-[11px] text-slate-500 block mb-1">自定义服务 ID (留空按产品代号)</label>
                    <Input value={cloudServiceId} onChange={(e) => setCloudServiceId(e.target.value)} className="h-8 text-xs font-mono" />
                  </div>
                </div>
                <textarea
                  value={offlineMetaJson}
                  onChange={(e) => setOfflineMetaJson(e.target.value)}
                  rows={4}
                  placeholder="如处于内网环境无法访问公网，可在此粘贴阿里云 api-docs.json 离线内容..."
                  className="w-full rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 p-2 text-xs font-mono"
                />
              </div>
            )}

            <div className="flex justify-end">
              <Button type="submit" size="sm" disabled={isImportingCloud} className="h-8 text-xs gap-1.5 cursor-pointer">
                <Download className="h-3.5 w-3.5" />
                <span>{isImportingCloud ? '拉取并注册中...' : '一键接入到平台'}</span>
              </Button>
            </div>
          </form>
        </CardContent>
      </Card>
    </div>
  )
}
