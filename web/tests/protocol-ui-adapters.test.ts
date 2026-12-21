import test from 'node:test'
import assert from 'node:assert/strict'
import { getServiceProtocolMeta, resolveProtocolUiAdapter } from '../src/lib/protocol-ui-adapters.ts'

test('resolveProtocolUiAdapter routes all known protocols and falls back cleanly', () => {
  assert.equal(resolveProtocolUiAdapter('rest').id, 'tc_im_v4')
  assert.equal(resolveProtocolUiAdapter('api3').id, 'tc_api3')
  assert.equal(resolveProtocolUiAdapter('aliyun_acs3').id, 'aliyun_acs3')
  assert.equal(resolveProtocolUiAdapter('openapi').id, 'openapi_http')
  assert.equal(resolveProtocolUiAdapter('custom_http_rpc').id, 'openapi_http')
  assert.equal(resolveProtocolUiAdapter('future_graphql' as any).id, 'openapi_http')
})

test('tencentApi3Adapter scopes Doc ID 30427 live hint strictly to live service', () => {
  const api3 = resolveProtocolUiAdapter('api3')
  const invokeResponse = {
    response: {
      Response: {
        Error: { Code: 'InvalidParameterValue', Message: 'bad param' },
      },
    },
  }

  const liveDiag = api3.getErrorDiagnostic({
    invokeResponse,
    isOk: false,
    isDryRun: false,
    statusLabel: 'ERR',
    serviceId: 'live',
  })
  assert.ok(liveDiag)
  assert.equal(liveDiag.badge, 'Doc ID 30427')
  assert.match(liveDiag.suggestion, /流名/)

  const trtcDiag = api3.getErrorDiagnostic({
    invokeResponse,
    isOk: false,
    isDryRun: false,
    statusLabel: 'ERR',
    serviceId: 'trtc',
  })
  assert.ok(trtcDiag)
  assert.equal(trtcDiag.badge, 'TC3 Error')
  assert.doesNotMatch(trtcDiag.suggestion, /流名/)
  assert.match(trtcDiag.suggestion, /CAM/)
})

test('tencentImRestAdapter provides MsgBody quick actions and standard query params', () => {
  const im = resolveProtocolUiAdapter('rest')
  const actions = im.getFieldQuickActions({
    name: 'MsgBody',
    label: 'MsgBody',
    type: 'list',
    required: true,
    default: [],
    placeholder: '',
    help_text: '',
    aliases: [],
  })
  assert.equal(actions.length, 2)
  assert.equal(im.getFieldQuickActions({ name: 'To_Account', label: '', type: 'string', required: true, default: '', placeholder: '', help_text: '', aliases: [] }).length, 0)

  const qp = im.getAutoQueryParams({
    api: { api_id: 'x', name: 'x', service_name: 'openim', command: 'sendmsg', category: '', subcategory: '', doc_url: '', description: '', fields: [], sample_payload: {} },
    service: null,
    activeEnv: null,
    endpointHost: 'console.tim.qq.com',
    fullCommand: 'v4/openim/sendmsg',
    fullUrl: 'https://console.tim.qq.com/v4/openim/sendmsg',
    httpMethod: 'POST',
    openApiBaseUrl: '',
    openApiPathTemplate: '',
    draft: null,
    jsonText: '{}',
    defaultSdkAppId: '1400000000',
    defaultRegion: 'ap-guangzhou',
    hasBody: true,
  })
  assert.deepEqual(
    qp.map((p) => p.key),
    ['sdkappid', 'identifier', 'usersig', 'random', 'contenttype']
  )
})

test('getDocConfig accurately maps capabilities across all 5 protocols without hardcoding', () => {
  const baseService = (id: string, protocol: any) => ({
    id,
    name: id,
    protocol,
    endpoint: '',
    baseUrl: 'https://api.example.com',
  }) as any

  const imCfg = resolveProtocolUiAdapter('rest').getDocConfig(null, baseService('im', 'rest'))
  assert.equal(imCfg.sourceKind, 'tencent_scraper')
  assert.equal(imCfg.supportsDocScraper, true)
  assert.equal(imCfg.supportsTreeSync, 'im_tree')
  assert.equal(imCfg.supportsSpecSync, false)
  assert.equal(imCfg.supportsCommonSpecs, false)

  const liveCfg = resolveProtocolUiAdapter('api3').getDocConfig(null, baseService('live', 'api3'))
  assert.equal(liveCfg.sourceKind, 'tencent_scraper')
  assert.equal(liveCfg.supportsDocScraper, true)
  assert.equal(liveCfg.supportsTreeSync, 'live_catalog')
  assert.equal(liveCfg.supportsCommonSpecs, true)

  const otherApi3Cfg = resolveProtocolUiAdapter('api3').getDocConfig(null, baseService('trtc', 'api3'))
  assert.equal(otherApi3Cfg.supportsDocScraper, true)
  assert.equal(otherApi3Cfg.supportsTreeSync, null)
  assert.equal(otherApi3Cfg.supportsCommonSpecs, false)

  const aliyunCfg = resolveProtocolUiAdapter('aliyun_acs3').getDocConfig(
    null,
    baseService('ali_ecs', 'aliyun_acs3')
  )
  assert.equal(aliyunCfg.sourceKind, 'schema_meta')
  assert.equal(aliyunCfg.supportsDocScraper, false)
  assert.equal(aliyunCfg.supportsTreeSync, null)
  assert.equal(aliyunCfg.supportsSpecSync, false)
  assert.equal(aliyunCfg.supportsCommonSpecs, false)
  assert.equal(aliyunCfg.externalDocLabel, '阿里云官方文档')

  const openApiCfg = resolveProtocolUiAdapter('openapi').getDocConfig(
    null,
    baseService('petstore', 'openapi')
  )
  assert.equal(openApiCfg.sourceKind, 'openapi_spec')
  assert.equal(openApiCfg.supportsDocScraper, false)
  assert.equal(openApiCfg.supportsTreeSync, null)
  assert.equal(openApiCfg.supportsSpecSync, true)
  assert.equal(openApiCfg.supportsCommonSpecs, false)

  const customCfg = resolveProtocolUiAdapter('custom_http_rpc').getDocConfig(
    { protocol: 'custom_http_rpc' } as any,
    baseService('internal_rpc', 'custom_http_rpc')
  )
  assert.equal(customCfg.sourceKind, 'schema_meta')
  assert.equal(customCfg.libraryBadgeLabel, '自定义服务文档库')
  assert.equal(customCfg.supportsDocScraper, false)
  assert.equal(customCfg.supportsSpecSync, false)
  assert.equal(customCfg.supportsTreeSync, null)
})

test('getServiceProtocolMeta labels all protocols accurately without binary Tencent fallback', () => {
  assert.deepEqual(getServiceProtocolMeta({ protocol: 'openapi' }), {
    label: 'OpenAPI',
    isExternal: true,
    badgeTone: 'purple',
  })
  assert.deepEqual(getServiceProtocolMeta({ protocol: 'aliyun_acs3' }), {
    label: '阿里云',
    isExternal: true,
    badgeTone: 'amber',
  })
  assert.deepEqual(getServiceProtocolMeta({ protocol: 'custom_http_rpc' }), {
    label: '自定义服务',
    isExternal: true,
    badgeTone: 'indigo',
  })
  assert.deepEqual(getServiceProtocolMeta({ protocol: 'api3' }), {
    label: '腾讯云',
    isExternal: false,
    badgeTone: 'blue',
  })
  assert.deepEqual(getServiceProtocolMeta({ protocol: 'rest' }), {
    label: '腾讯云',
    isExternal: false,
    badgeTone: 'blue',
  })
})
