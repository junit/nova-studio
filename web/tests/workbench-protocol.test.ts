import test from 'node:test'
import assert from 'node:assert/strict'
import {
  buildOpenApiAuthHeaders,
  buildOpenApiCurl,
  buildOpenApiUrlPreview,
  classifyInvokeResponse,
  getApiHttpMethod,
  getDefaultRequestTab,
  getOpenApiAuthQueryParam,
  hasRealCurlCredentials,
  maskCurlCredentials,
  partitionOpenApiFields,
  resolveApiProtocol,
  resolveOpenApiBaseUrl,
  resolveOpenApiPathTemplate,
} from '../src/lib/workbench-protocol.ts'

test('resolveApiProtocol separates openapi, api3, and im rest cleanly', () => {
  assert.equal(
    resolveApiProtocol({ protocol: 'openapi', service_type: 'petstore' }, null),
    'openapi'
  )
  assert.equal(
    resolveApiProtocol({ service_type: 'petstore' }, { protocol: 'openapi', id: 'petstore' }),
    'openapi'
  )
  assert.equal(resolveApiProtocol({ service_type: 'live' }, null), 'api3')
  assert.equal(resolveApiProtocol({ service_type: 'im' }, null), 'rest')
  assert.equal(resolveApiProtocol(null, null), 'rest')
})

test('getApiHttpMethod and path template resolution support full HTTP verbs', () => {
  assert.equal(getApiHttpMethod({ http_method: 'get' }), 'GET')
  assert.equal(getApiHttpMethod({ http_method: 'delete' }), 'DELETE')
  assert.equal(getApiHttpMethod(null), 'POST')

  assert.equal(
    resolveOpenApiPathTemplate({ path_template: '/pet/{petId}', command: 'GET /pet/{petId}' }),
    '/pet/{petId}'
  )
  assert.equal(
    resolveOpenApiPathTemplate({ command: 'DELETE orders/{orderId}' }),
    '/orders/{orderId}'
  )
})

test('resolveOpenApiBaseUrl preserves http/https scheme and base path', () => {
  const service = {
    id: 'petstore',
    name: 'Petstore',
    shortName: 'Petstore',
    tag: 'PET',
    description: '',
    iconName: 'cloud' as const,
    badgeColor: 'purple',
    protocol: 'openapi' as const,
    baseUrl: 'https://petstore3.swagger.io/api/v3/',
    environments: [
      {
        id: 'dev',
        name: '内网测试',
        tag: 'DEV',
        base_url: 'http://10.20.30.40:8080/internal-v2/',
        auth_type: 'bearer',
        is_active: true,
      },
    ],
  }
  assert.equal(
    resolveOpenApiBaseUrl({ endpoint: 'https://fallback.example.com' }, service),
    'http://10.20.30.40:8080/internal-v2'
  )
})

test('partitionOpenApiFields classifies path, query, header, body and backfills missing template vars', () => {
  const api = {
    http_method: 'PUT',
    path_template: '/stores/{storeId}/pets/{petId}',
    command: 'PUT /stores/{storeId}/pets/{petId}',
    param_locations: {
      storeId: 'path',
      dryRun: 'query',
      'X-Request-Id': 'header',
      name: 'body',
    },
    fields: [
      {
        name: 'storeId',
        label: 'storeId',
        type: 'string',
        required: false,
        default: '',
        placeholder: '',
        help_text: '',
        aliases: [],
      },
      {
        name: 'dryRun',
        label: 'dryRun',
        type: 'boolean',
        required: false,
        default: false,
        placeholder: '',
        help_text: '',
        aliases: [],
      },
      {
        name: 'X-Request-Id',
        label: 'X-Request-Id',
        type: 'string',
        required: false,
        default: '',
        placeholder: '',
        help_text: '',
        aliases: [],
      },
      {
        name: 'name',
        label: 'name',
        type: 'string',
        required: true,
        default: '',
        placeholder: '',
        help_text: '',
        aliases: [],
      },
    ],
  }

  const partitions = partitionOpenApiFields(api, api.fields)
  assert.deepEqual(
    partitions.pathFields.map((f) => [f.name, f.required]),
    [
      ['storeId', true],
      ['petId', true],
    ]
  )
  assert.deepEqual(
    partitions.queryFields.map((f) => f.name),
    ['dryRun']
  )
  assert.deepEqual(
    partitions.headerFields.map((f) => f.name),
    ['X-Request-Id']
  )
  assert.deepEqual(
    partitions.bodyFields.map((f) => f.name),
    ['name']
  )
})

test('getDefaultRequestTab chooses params for bodyless GET/DELETE OpenAPI and body otherwise', () => {
  assert.equal(
    getDefaultRequestTab({
      protocol: 'openapi',
      http_method: 'GET',
      path_template: '/pet/{petId}',
      command: 'GET /pet/{petId}',
      param_locations: { petId: 'path' },
      fields: [],
    }),
    'params'
  )
  assert.equal(
    getDefaultRequestTab({
      protocol: 'openapi',
      http_method: 'POST',
      path_template: '/pet',
      command: 'POST /pet',
      param_locations: { name: 'body' },
      fields: [
        {
          name: 'name',
          label: 'name',
          type: 'string',
          required: true,
          default: 'doggie',
          placeholder: '',
          help_text: '',
          aliases: [],
        },
      ],
    }),
    'body'
  )
})

test('buildOpenApiUrlPreview resolves path params, flags missing ones, and encodes array query params', () => {
  const preview = buildOpenApiUrlPreview({
    baseUrl: 'https://petstore3.swagger.io/api/v3',
    pathTemplate: '/pet/{petId}/tags/{tagId}',
    paramLocations: { petId: 'path', status: 'query', tags: 'query' },
    payload: {
      petId: 10,
      status: ['available', 'pending'],
      emptyIgnored: '',
    },
    httpMethod: 'GET',
  })

  assert.equal(preview.resolvedPath, '/pet/10/tags/{tagId}')
  assert.deepEqual(preview.missingPathParams, ['tagId'])
  assert.equal(preview.queryString, 'status=available&status=pending')
  assert.equal(
    preview.fullUrl,
    'https://petstore3.swagger.io/api/v3/pet/10/tags/%7BtagId%7D'.replace('%7BtagId%7D', '{tagId}') +
      '?status=available&status=pending'
  )
})

test('buildOpenApiAuthHeaders and getOpenApiAuthQueryParam reflect environment auth cleanly', () => {
  const service = {
    id: 'orders',
    name: 'Orders',
    shortName: 'Orders',
    tag: 'ORD',
    description: '',
    iconName: 'cloud' as const,
    badgeColor: 'purple',
    protocol: 'openapi' as const,
    environments: [
      {
        id: 'prod',
        name: 'PROD',
        tag: 'PROD',
        base_url: 'https://orders.example.com',
        auth_type: 'api_key',
        auth_config: { in: 'query', name: 'x_token' },
        has_credentials: true,
        is_active: true,
      },
    ],
  }
  const headers = buildOpenApiAuthHeaders(service, true)
  assert.equal(headers.some((h) => h.key === 'Content-Type'), true)
  assert.equal(headers.some((h) => h.key === 'X-API-Key'), false)

  const qAuth = getOpenApiAuthQueryParam(service)
  assert.equal(qAuth?.key, 'x_token')
})

test('buildOpenApiCurl omits -d for GET and escapes single quotes for POST body', () => {
  const getCurl = buildOpenApiCurl({
    baseUrl: 'http://localhost:9000',
    pathTemplate: '/pet/{petId}',
    paramLocations: { petId: 'path', expand: 'query' },
    payload: { petId: '42', expand: 'owner' },
    httpMethod: 'GET',
    authType: 'bearer',
  })
  assert.ok(getCurl.includes('curl -X GET "http://localhost:9000/pet/42?expand=owner"'))
  assert.ok(getCurl.includes('-H "Authorization: Bearer <token>"'))
  assert.equal(getCurl.includes(' -d '), false)

  const postCurl = buildOpenApiCurl({
    baseUrl: 'https://api.example.com',
    pathTemplate: '/pet',
    paramLocations: { name: 'body', 'X-Trace': 'header' },
    payload: { name: "Bob's Pet", 'X-Trace': 'tr-1' },
    httpMethod: 'POST',
  })
  assert.ok(postCurl.includes('-H "X-Trace: tr-1"'))
  assert.ok(postCurl.includes(`-d '{\n  "name": "Bob'\\''s Pet"\n}'`))
})

test('hasRealCurlCredentials & maskCurlCredentials cover IM, TC3, Bearer, API-Key, and Query secrets', () => {
  assert.equal(
    hasRealCurlCredentials('curl -X GET "https://example.com" -H "Authorization: Bearer <redacted>"'),
    false
  )
  assert.equal(
    hasRealCurlCredentials('curl -X POST "https://live.tencentcloudapi.com" -H "Authorization: TC3-HMAC-SHA256 Credential=YOUR_SECRET_ID/..."'),
    false
  )

  const bearerCurl =
    'curl -X GET "https://api.example.com/v1/me?api_key=sec_12345" -H \'Authorization: Bearer sk-live-1234567890abcdefghij\''
  assert.equal(hasRealCurlCredentials(bearerCurl), true)
  const maskedBearer = maskCurlCredentials(bearerCurl)
  assert.equal(maskedBearer.includes('sk-live-1234567890abcdefghij'), false)
  assert.equal(maskedBearer.includes('sec_12345'), false)
  assert.ok(maskedBearer.includes('api_key=******'))
  assert.ok(maskedBearer.includes('Bearer sk-live-12...******...efghij'))
})

test('classifyInvokeResponse handles OpenAPI statuses without triggering Tencent Doc 30427', () => {
  const created = classifyInvokeResponse(
    {
      dry_run: false,
      protocol: 'openapi',
      cost_ms: 35,
      response: {
        ActionStatus: 'OK',
        ErrorCode: 0,
        HttpStatus: 201,
        ResponseHeaders: { 'x-request-id': 'req-1' },
        Response: { id: 99, Error: { Code: 'NotTencentError' } },
        _env_name: 'Staging',
        _env_tag: 'STG',
      },
    },
    'openapi'
  )
  assert.equal(created.isOk, true)
  assert.equal(created.statusLabel, '201 Created')
  assert.equal(created.isTencentApi3Error, false)
  assert.deepEqual(created.prettyPayload, { id: 99, Error: { Code: 'NotTencentError' } })
  assert.deepEqual(created.responseHeaders, { 'x-request-id': 'req-1' })

  const notFound = classifyInvokeResponse(
    {
      dry_run: false,
      protocol: 'openapi',
      response: {
        ActionStatus: 'FAIL',
        ErrorCode: 404,
        ErrorInfo: 'HTTP 404',
        HttpStatus: 404,
        ResponseHeaders: { 'content-type': 'application/json' },
        Response: { message: 'Pet not found' },
      },
    },
    'openapi'
  )
  assert.equal(notFound.isOk, false)
  assert.equal(notFound.statusLabel, '404 Not Found')
  assert.equal(notFound.isTencentApi3Error, false)

  const tc3Error = classifyInvokeResponse(
    {
      dry_run: false,
      response: {
        Response: {
          Error: { Code: 'InvalidParameter', Message: 'bad param' },
          RequestId: 'req-tc3',
        },
      },
    },
    'api3'
  )
  assert.equal(tc3Error.isOk, false)
  assert.equal(tc3Error.statusLabel, 'FAIL (InvalidParameter)')
  assert.equal(tc3Error.isTencentApi3Error, true)
})
