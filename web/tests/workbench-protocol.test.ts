import test from 'node:test'
import assert from 'node:assert/strict'
import {
  buildOpenApiAuthHeaders,
  buildOpenApiCurl,
  buildOpenApiCurlFromDraft,
  buildOpenApiRequestOptions,
  buildOpenApiUrlPreview,
  buildOpenApiUrlPreviewFromDraft,
  classifyInvokeResponse,
  createInitialOpenApiDraft,
  getApiHttpMethod,
  getDefaultRequestTab,
  getOpenApiAuthQueryParam,
  hasRealCurlCredentials,
  maskCurlCredentials,
  partitionOpenApiFields,
  resolveApiProtocol,
  resolveOpenApiBaseUrl,
  resolveOpenApiPathTemplate,
  resolveProtocolCapabilities,
  createInitialRequestDraft,
  sanitizeDraftForStorage,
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
  assert.ok(getCurl.includes(`curl -X GET 'http://localhost:9000/pet/42?expand=owner'`))
  assert.ok(getCurl.includes(`-H 'Authorization: Bearer <token>'`))
  assert.equal(getCurl.includes(' -d '), false)

  const postCurl = buildOpenApiCurl({
    baseUrl: 'https://api.example.com',
    pathTemplate: '/pet',
    paramLocations: { name: 'body', 'X-Trace': 'header' },
    payload: { name: "Bob's Pet", 'X-Trace': 'tr-1' },
    httpMethod: 'POST',
  })
  assert.ok(postCurl.includes(`-H 'X-Trace: tr-1'`))
  assert.ok(postCurl.includes(`-d '{\n  "name": "Bob'\\''s Pet"\n}'`))

  const deleteWithBodyCurl = buildOpenApiCurl({
    baseUrl: 'https://api.example.com',
    pathTemplate: '/pets',
    paramLocations: { ids: 'body' },
    payload: { ids: [1, 2] },
    httpMethod: 'DELETE',
  })
  assert.ok(deleteWithBodyCurl.includes(`curl -X DELETE 'https://api.example.com/pets'`))
  assert.ok(deleteWithBodyCurl.includes('-H "Content-Type: application/json; charset=utf-8"'))
  assert.ok(deleteWithBodyCurl.includes('"ids": [\n    1,\n    2\n  ]'))
})

test('buildOpenApiUrlPreview flags whitespace-only path parameter as missing', () => {
  const preview = buildOpenApiUrlPreview({
    baseUrl: 'https://petstore3.swagger.io/api/v3',
    pathTemplate: '/pet/{petId}',
    paramLocations: { petId: 'path' },
    payload: { petId: '   ' },
    httpMethod: 'GET',
  })
  assert.deepEqual(preview.missingPathParams, ['petId'])
  assert.equal(preview.resolvedPath, '/pet/{petId}')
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

test('createInitialOpenApiDraft handles binary, top-level JSON array, cookie, enum, and raw XML specs', () => {
  const binaryApi: any = {
    api_id: 'oa_pet_upload',
    name: 'Uploads an image',
    protocol: 'openapi',
    http_method: 'POST',
    path_template: '/pet/{petId}/uploadImage',
    command: 'uploadFile',
    request_body_mode: 'binary',
    request_content_type: 'application/octet-stream',
    param_locations: { petId: 'path', additionalMetadata: 'query', session: 'cookie' },
    fields: [
      { name: 'petId', label: 'petId', type: 'integer', required: true, default: 10, placeholder: '', help_text: '', aliases: [] },
      { name: 'additionalMetadata', label: 'additionalMetadata', type: 'string', required: false, default: '', placeholder: '', help_text: '', aliases: [], enum: ['front', 'side'] },
      { name: 'session', label: 'session', type: 'string', required: false, default: 's1', placeholder: '', help_text: '', aliases: [] },
    ],
    sample_payload: { petId: 10 },
  }

  const binDraft = createInitialOpenApiDraft(binaryApi)
  assert.equal(binDraft.bodyMode, 'binary')
  assert.equal(binDraft.contentType, 'application/octet-stream')
  assert.equal(binDraft.pathParams.petId, '10')
  assert.deepEqual(binDraft.queryParams[0].enumValues, ['front', 'side'])
  assert.equal(binDraft.cookies.length, 1)
  assert.equal(binDraft.cookies[0].key, 'session')
  assert.equal(binDraft.cookies[0].value, 's1')
  assert.equal(getDefaultRequestTab(binaryApi), 'body')

  const arrayApi: any = {
    api_id: 'oa_user_list',
    name: 'Create users with list',
    protocol: 'openapi',
    http_method: 'POST',
    path_template: '/user/createWithList',
    command: 'createUsersWithListInput',
    request_body_mode: 'json',
    request_body_schema_type: 'array',
    request_body_sample: [{ id: 1, username: 'alice' }],
    request_media_types: [
      { media_type: 'application/json', body_mode: 'json', sample: [{ id: 1, username: 'alice' }] },
      { media_type: 'application/xml', body_mode: 'raw', sample: '<users><user><username>alice</username></user></users>' },
    ],
    fields: [],
    sample_payload: {},
  }
  const arrDraft = createInitialOpenApiDraft(arrayApi)
  assert.equal(arrDraft.bodyMode, 'json')
  // Unified SchemaTreeForm now natively supports top-level JSON arrays
  assert.equal(arrDraft.jsonSubMode, 'form')
  assert.deepEqual(JSON.parse(arrDraft.bodyJsonText), [{ id: 1, username: 'alice' }])
  assert.equal(arrDraft.bodyRawText, '<users><user><username>alice</username></user></users>')
})

test('sanitizeDraftForStorage strips binary uploads and temporary auth secrets', () => {
  const sanitized = sanitizeDraftForStorage({
    pathParams: { petId: '1' },
    queryParams: [],
    headers: [],
    cookies: [],
    auth: {
      mode: 'bearer',
      token: 'super-secret-token',
      apiKeyIn: 'header',
      apiKeyName: 'X-API-Key',
    },
    bodyMode: 'binary',
    contentType: 'application/octet-stream',
    bodyJsonText: '{}',
    bodyJsonError: null,
    bodyRawText: '',
    bodyUrlEncoded: [],
    bodyFormData: [
      { id: '1', enabled: true, key: 'file', type: 'file', value: '', filename: 'a.png', dataBase64: 'AAAA', fileSize: 3 },
      { id: '2', enabled: true, key: 'note', type: 'text', value: 'hello' },
    ],
    bodyBinary: { filename: 'b.png', contentType: 'image/png', dataBase64: 'BBBB', fileSize: 3 },
    jsonSubMode: 'json',
  })
  assert.ok(sanitized)
  assert.equal(sanitized.auth.mode, 'inherit')
  assert.equal(sanitized.auth.token, undefined)
  assert.equal(sanitized.bodyBinary, null)
  assert.equal(sanitized.bodyFormData[0].dataBase64, undefined)
  assert.equal(sanitized.bodyFormData[1].value, 'hello')
})

test('buildOpenApiRequestOptions, URL preview, and cURL from draft handle all body modes and toggles', () => {
  const api: any = {
    api_id: 'oa_pet_tags',
    http_method: 'POST',
    path_template: '/pet/{petId}/uploadImage',
    fields: [{ name: 'tags', label: 'tags', type: 'list', required: false, default: [], placeholder: '', help_text: '', aliases: [] }],
  }
  const draft = {
    pathParams: { petId: '99' },
    queryParams: [
      { id: 'q1', enabled: true, key: 'tags', value: 'cute, fluffy', type: 'list' },
      { id: 'q2', enabled: false, key: 'skip', value: '1' },
    ],
    headers: [
      { id: 'h1', enabled: true, key: 'X-Trace', value: 't-1' },
      { id: 'h2', enabled: false, key: 'X-Off', value: '0' },
    ],
    cookies: [{ id: 'c1', enabled: true, key: 'sid', value: 'xyz' }],
    auth: { mode: 'bearer' as const, token: 'temp-tok' },
    bodyMode: 'binary' as const,
    contentType: 'application/octet-stream',
    bodyJsonText: '{}',
    bodyJsonError: null,
    bodyRawText: '',
    bodyUrlEncoded: [],
    bodyFormData: [],
    bodyBinary: { filename: 'dog.png', contentType: 'image/png', dataBase64: 'iVBORw==', fileSize: 4 },
    jsonSubMode: 'json' as const,
  }

  const { requestOptions, error } = buildOpenApiRequestOptions(draft, api)
  assert.equal(error, undefined)
  assert.deepEqual(requestOptions.path_params, { petId: '99' })
  assert.deepEqual(requestOptions.query_params, [{ key: 'tags', value: ['cute', 'fluffy'], enabled: true }])
  assert.deepEqual(requestOptions.headers, [{ key: 'X-Trace', value: 't-1', enabled: true }])
  assert.deepEqual(requestOptions.cookies, [{ key: 'sid', value: 'xyz', enabled: true }])
  assert.deepEqual(requestOptions.auth_override, { mode: 'bearer', token: 'temp-tok' })
  assert.equal(requestOptions.body_binary.filename, 'dog.png')

  const preview = buildOpenApiUrlPreviewFromDraft({
    baseUrl: 'https://petstore3.swagger.io/api/v3',
    pathTemplate: '/pet/{petId}/uploadImage',
    draft,
    api,
  })
  assert.equal(preview.fullUrl, 'https://petstore3.swagger.io/api/v3/pet/99/uploadImage?tags=cute&tags=fluffy')

  const curl = buildOpenApiCurlFromDraft({
    baseUrl: 'https://petstore3.swagger.io/api/v3',
    pathTemplate: '/pet/{petId}/uploadImage',
    httpMethod: 'POST',
    draft,
    api,
  })
  assert.ok(curl.includes('Authorization: Bearer <redacted>'))
  assert.equal(curl.includes('temp-tok'), false)
  assert.ok(curl.includes('-H "Cookie: sid=xyz"'))
  assert.ok(curl.includes('--data-binary "@dog.png"'))

  // Invalid JSON returns error cleanly
  const badJson = buildOpenApiRequestOptions({ ...draft, bodyMode: 'json', bodyJsonText: '[1, 2,' }, api)
  assert.ok(badJson.error && badJson.error.includes('JSON'))
})

test('classifyInvokeResponse surfaces OpenAPI multimedia fields and response cookies', () => {
  const imgResp = classifyInvokeResponse(
    {
      dry_run: false,
      protocol: 'openapi',
      response: {
        ActionStatus: 'OK',
        ErrorCode: 0,
        HttpStatus: 200,
        ResponseKind: 'image',
        ResponseContentType: 'image/png',
        ResponseBase64: 'iVBORw==',
        ResponseFilename: 'pet.png',
        ResponseSizeBytes: 128,
        ResponseCookies: [{ name: 'sid', value: 'abc', attributes: 'Path=/; HttpOnly' }],
        Response: '<image/png binary 128 bytes>',
      },
    },
    'openapi'
  )
  assert.equal(imgResp.isOk, true)
  assert.equal(imgResp.responseKind, 'image')
  assert.equal(imgResp.responseContentType, 'image/png')
  assert.equal(imgResp.responseBase64, 'iVBORw==')
  assert.equal(imgResp.responseFilename, 'pet.png')
  assert.equal(imgResp.responseSizeBytes, 128)
  assert.equal(imgResp.responseCookies?.length, 1)
  assert.equal(imgResp.responseCookies?.[0].name, 'sid')
})

test('aliyun_acs3 protocol capabilities, base URL normalization, masking, response classification & ROA draft', () => {
  const aliyunApi = {
    api_id: 'DescribeClusterDetail',
    service_type: 'cs',
    protocol: 'aliyun_acs3',
    protocol_id: 'aliyun_acs3',
    style: 'roa',
    http_method: 'GET',
    path_template: '/clusters/{ClusterId}',
    endpoint: 'cs.cn-hangzhou.aliyuncs.com',
    action: 'DescribeClusterDetail',
    version: '2015-12-15',
    param_locations: { ClusterId: 'path', Filter: 'query' },
    fields: [
      { name: 'ClusterId', label: 'ClusterId', type: 'string', required: true, default: '', placeholder: 'c-123', help_text: '', aliases: [], location: 'path' },
      { name: 'Filter', label: 'Filter', type: 'string', required: false, default: 'all', placeholder: '', help_text: '', aliases: [], location: 'query' },
    ],
  } as any

  assert.equal(resolveApiProtocol(aliyunApi, null), 'aliyun_acs3')
  const caps = resolveProtocolCapabilities(aliyunApi, null)
  assert.equal(caps.protocol_id, 'aliyun_acs3')
  assert.equal(caps.provider, 'alibaba_cloud')
  assert.equal(caps.supports_path_params, true)
  assert.equal(caps.supports_query_params, true)
  assert.equal(caps.supports_custom_headers, true)
  assert.equal(caps.credential_scope_mode, 'provider_shared')

  assert.equal(resolveProtocolCapabilities({ service_type: 'im' } as any, null).protocol_id, 'tc_im_v4')
  assert.equal(resolveProtocolCapabilities({ service_type: 'live' } as any, null).protocol_id, 'tc_api3')

  // Bare endpoint hostnames normalize to https://
  assert.equal(
    resolveOpenApiBaseUrl({ endpoint: 'ecs.cn-hangzhou.aliyuncs.com/' }, null),
    'https://ecs.cn-hangzhou.aliyuncs.com'
  )

  // ACS3 curl credential detection + masking (including x-acs-security-token)
  const acsCurl =
    'curl -X POST "https://ecs.cn-hangzhou.aliyuncs.com/" ' +
    '-H "x-acs-security-token: sts-secret-token-xyz" ' +
    '-H "Authorization: ACS3-HMAC-SHA256 Credential=LTAI5t12345,SignedHeaders=host;x-acs-date,Signature=abcdef0123456789"'
  assert.equal(hasRealCurlCredentials(acsCurl), true)
  const maskedAcs = maskCurlCredentials(acsCurl)
  assert.ok(maskedAcs.includes('Signature=******'))
  assert.equal(maskedAcs.includes('abcdef0123456789'), false)
  assert.ok(maskedAcs.includes('x-acs-security-token: ******'))
  assert.equal(maskedAcs.includes('sts-secret-token-xyz'), false)

  // classifyInvokeResponse handles Aliyun OK, Code/Message business error, and dry-run
  const aliOk = classifyInvokeResponse(
    { dry_run: false, protocol: 'aliyun_acs3', response: { ActionStatus: 'OK', HttpStatus: 200, RequestId: 'req-1' } },
    'aliyun_acs3'
  )
  assert.equal(aliOk.isOk, true)
  assert.equal(aliOk.statusLabel, '200 OK')

  const aliErr = classifyInvokeResponse(
    { dry_run: false, protocol: 'aliyun_acs3', response: { ActionStatus: 'FAIL', HttpStatus: 400, ErrorCode: 'InvalidParameter', ErrorInfo: 'bad cluster', Code: 'InvalidParameter', Message: 'bad cluster' } },
    'aliyun_acs3'
  )
  assert.equal(aliErr.isOk, false)
  assert.equal(aliErr.errorCode, 'InvalidParameter')
  assert.equal(aliErr.errorMessage, 'bad cluster')

  const aliDry = classifyInvokeResponse(
    { dry_run: true, protocol: 'aliyun_acs3', request_sent: { url: 'https://cs.cn-hangzhou.aliyuncs.com/clusters/c-1' } },
    'aliyun_acs3'
  )
  assert.equal(aliDry.isDryRun, true)
  assert.equal(aliDry.statusLabel, 'PREVIEW (DRY-RUN)')

  // createInitialRequestDraft routes ROA path/query params properly
  const roaDraft = createInitialRequestDraft(aliyunApi)
  assert.equal('ClusterId' in roaDraft.pathParams, true)
  assert.ok(roaDraft.queryParams.some((q) => q.key === 'Filter'))
})

test('classifyInvokeResponse consumes canonical InvocationResult envelopes directly without guessing', () => {
  const canonicalOk = classifyInvokeResponse({
    dry_run: false,
    invocation: {
      ok: true,
      protocol_id: 'openapi_http',
      status: { code: 201, label: '201 Created', category: 'success' },
      error: null,
      http_status: 201,
      payload: {
        kind: 'json',
        data: { created: true, ActionStatus: 'CUSTOM_BUSINESS_FIELD' },
        content_type: 'application/json',
        size_bytes: 42,
        base64: null,
        filename: '',
      },
      headers: { 'x-request-id': 'req-123' },
      cookies: [{ name: 'sid', value: 'c1', attributes: 'Path=/' }],
      env_snapshot: { env_id: 'prod', env_name: '生产环境', env_tag: 'PROD' },
      executed_url: 'https://api.example.com/items',
    },
  })
  assert.equal(canonicalOk.isOk, true)
  assert.equal(canonicalOk.statusLabel, '201 Created')
  assert.equal(canonicalOk.httpStatus, 201)
  assert.equal(canonicalOk.responseKind, 'json')
  assert.equal(canonicalOk.prettyPayload.created, true)
  assert.equal(canonicalOk.envName, '生产环境')
  assert.equal(canonicalOk.executedUrl, 'https://api.example.com/items')

  const canonicalXmlErr = classifyInvokeResponse({
    dry_run: false,
    invocation: {
      ok: false,
      protocol_id: 'openapi_http',
      status: { code: 'NoSuchEntity', label: 'HTTP 404', category: 'client_error' },
      error: { code: 'NoSuchEntity', message: 'Role does not exist', retryable: false, details: {} },
      http_status: 404,
      payload: {
        kind: 'xml',
        data: '<ErrorResponse><Error><Code>NoSuchEntity</Code></Error></ErrorResponse>',
        content_type: 'text/xml',
        size_bytes: 69,
      },
      headers: {},
      cookies: [],
      env_snapshot: { env_id: 'aws', env_name: 'AWS Prod', env_tag: 'PROD' },
      executed_url: 'https://iam.amazonaws.com/',
    },
  })
  assert.equal(canonicalXmlErr.isOk, false)
  assert.equal(canonicalXmlErr.errorCode, 'NoSuchEntity')
  assert.equal(canonicalXmlErr.errorMessage, 'Role does not exist')
  assert.equal(canonicalXmlErr.responseKind, 'xml')
})

test('custom_http_rpc resolves protocol capabilities, default tab, and canonical business error responses', () => {
  const customApi: any = {
    api_id: 'wecom_sendText',
    service: 'wecom_custom',
    protocol_id: 'custom_http_rpc',
    protocol: 'custom_http_rpc',
    http_method: 'POST',
    path_template: '/cgi-bin/message/send',
    command: 'message.send',
    request_body_mode: 'json',
    fields: [{ name: 'touser', label: 'touser', type: 'string', required: true, aliases: [] }],
    sample_payload: { touser: 'alice' },
  }

  assert.equal(resolveApiProtocol(customApi), 'custom_http_rpc')
  const caps = resolveProtocolCapabilities(customApi)
  assert.equal(caps.protocol_id, 'custom_http_rpc')
  assert.equal(caps.supports_custom_method, true)
  assert.equal(caps.supports_custom_headers, true)
  assert.equal(caps.supports_doc_sync, false)
  assert.equal(getDefaultRequestTab(customApi), 'body')

  const bizErr = classifyInvokeResponse(
    {
      dry_run: false,
      protocol_id: 'custom_http_rpc',
      invocation: {
        ok: false,
        protocol_id: 'custom_http_rpc',
        status: { code: 45009, label: 'FAIL (45009)', category: 'rate_limited' },
        error: { code: 45009, message: 'api freq out of limit', retryable: true, details: {} },
        http_status: 200,
        payload: {
          kind: 'json',
          data: { errcode: 45009, errmsg: 'api freq out of limit' },
          content_type: 'application/json',
          size_bytes: 49,
        },
        headers: {},
        cookies: [],
      },
    },
    'custom_http_rpc'
  )
  assert.equal(bizErr.isOk, false)
  assert.equal(bizErr.httpStatus, 200)
  assert.equal(bizErr.errorCode, 45009)
  assert.equal(bizErr.errorMessage, 'api freq out of limit')
  assert.equal(bizErr.statusLabel, 'FAIL (45009)')
})

test('buildOpenApiUrlPreviewFromDraft and buildOpenApiCurlFromDraft apply custom_http_rpc rpc_profile live preview', () => {
  const erpApi: any = {
    api_id: 'erp_createOrder',
    service_type: 'erp_custom',
    protocol: 'custom_http_rpc',
    protocol_id: 'custom_http_rpc',
    http_method: 'POST',
    path_template: '/ignored',
    command: 'createOrder',
    action: 'erp.order.create',
    version: '2026-01',
    rpc_profile: {
      dispatch_mode: 'rpc',
      rpc_path: '/gateway/rpc',
      action_in: 'body',
      action_param: 'method',
      version_in: 'header',
      version_param: 'X-Rpc-Version',
      body_envelope: {
        wrapper_key: 'data',
        static_fields: { format: 'json' },
      },
    },
    fields: [],
    sample_payload: {},
  }
  const erpSvc: any = {
    id: 'erp_custom',
    name: 'ERP Gateway',
    shortName: 'ERP',
    protocol: 'custom_http_rpc',
    baseUrl: 'https://gw.internal.local',
  }
  const draft = createInitialOpenApiDraft(erpApi)
  draft.bodyMode = 'json'
  draft.bodyJsonText = '{"sku":"S1"}'

  const urlInfo = buildOpenApiUrlPreviewFromDraft({
    baseUrl: 'https://gw.internal.local',
    pathTemplate: '/ignored',
    draft,
    api: erpApi,
    service: erpSvc,
  })
  assert.equal(urlInfo.fullUrl, 'https://gw.internal.local/gateway/rpc')

  const curl = buildOpenApiCurlFromDraft({
    baseUrl: 'https://gw.internal.local',
    pathTemplate: '/ignored',
    httpMethod: 'POST',
    draft,
    api: erpApi,
    service: erpSvc,
  })
  assert.match(curl, /https:\/\/gw\.internal\.local\/gateway\/rpc/)
  assert.match(curl, /-H "X-Rpc-Version: 2026-01"/)
  assert.match(curl, /"format":"json"/)
  assert.match(curl, /"method":"erp\.order\.create"/)
  assert.match(curl, /"data":\{"sku":"S1"\}/)
})

test('auth.mode headers override builds request_options, redacts cURL, and strips secrets for storage', () => {
  const api: any = {
    api_id: 'svc_ping',
    name: 'Ping',
    service_type: 'svc',
    protocol: 'openapi',
    http_method: 'GET',
    path_template: '/ping',
    command: 'GET /ping',
    fields: [],
    sample_payload: {},
  }
  const draft = createInitialOpenApiDraft(api)
  draft.auth = {
    mode: 'headers',
    headers: [{ id: 'ah1', enabled: true, key: 'X-Custom-Auth', value: 'top-secret' }],
  }

  const { requestOptions, error } = buildOpenApiRequestOptions(draft, api)
  assert.equal(error, undefined)
  assert.deepEqual(requestOptions.auth_override, {
    mode: 'headers',
    headers: { 'X-Custom-Auth': 'top-secret' },
  })

  const curl = buildOpenApiCurlFromDraft({
    baseUrl: 'https://api.example.com',
    pathTemplate: '/ping',
    httpMethod: 'GET',
    draft,
    api,
    service: null,
  })
  assert.match(curl, /-H "X-Custom-Auth: <redacted>"/)
  assert.equal(curl.includes('top-secret'), false)

  const sanitized = sanitizeDraftForStorage(draft)
  assert.equal(sanitized?.auth.mode, 'inherit')
  assert.equal(sanitized?.auth.headers, undefined)
})

test('query array params honor style and explode in URL preview and request options', () => {
  const api: any = {
    api_id: 'svc_list',
    name: 'List',
    service_type: 'svc',
    protocol: 'openapi',
    http_method: 'GET',
    path_template: '/items',
    command: 'GET /items',
    param_locations: { tags: 'query', ids: 'query', scopes: 'query' },
    fields: [
      { name: 'tags', label: 'tags', type: 'list', required: false, default: null, placeholder: '', help_text: '', aliases: [], style: 'form', explode: true },
      { name: 'ids', label: 'ids', type: 'list', required: false, default: null, placeholder: '', help_text: '', aliases: [], style: 'form', explode: false },
      { name: 'scopes', label: 'scopes', type: 'list', required: false, default: null, placeholder: '', help_text: '', aliases: [], style: 'pipeDelimited', explode: false },
    ],
    sample_payload: { tags: 'a, b', ids: '1, 2', scopes: 'read|write' },
  }
  const draft = createInitialOpenApiDraft(api)
  const preview = buildOpenApiUrlPreviewFromDraft({
    baseUrl: 'https://api.example.com',
    pathTemplate: '/items',
    draft,
    api,
    service: null,
  })
  assert.equal(preview.queryString, 'tags=a&tags=b&ids=1%2C2&scopes=read%7Cwrite')

  const { requestOptions } = buildOpenApiRequestOptions(draft, api)
  assert.deepEqual(requestOptions.query_params, [
    { key: 'tags', value: ['a', 'b'], enabled: true, style: 'form', explode: true },
    { key: 'ids', value: ['1', '2'], enabled: true, style: 'form', explode: false },
    { key: 'scopes', value: ['read', 'write'], enabled: true, style: 'pipeDelimited', explode: false },
  ])
})
