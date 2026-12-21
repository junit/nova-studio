import test from 'node:test'
import assert from 'node:assert/strict'
import { resolveProtocolUiAdapter } from '../src/lib/protocol-ui-adapters.ts'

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
