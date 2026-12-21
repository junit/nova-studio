import test from 'node:test'
import assert from 'node:assert/strict'
import {
  buildOpenApiEndpointTree,
  collectAllTreeKeys,
  collectNodeApiIds,
  deriveEndpointTreePath,
  filterOpenApiEndpoints,
  getBodyModeTag,
  type OpenApiTreeEndpoint,
} from '../src/lib/openapi-tree.ts'

const SAMPLE_ENDPOINTS: OpenApiTreeEndpoint[] = [
  {
    api_id: 'oa_pet_find',
    name: 'Finds Pets by status',
    http_method: 'GET',
    path_template: '/pet/findByStatus',
    category: 'pet',
    subcategory: '常规',
    path: ['pet', '常规'],
    access_level: 'read',
    request_body_mode: 'none',
  },
  {
    api_id: 'oa_pet_upload',
    name: 'Uploads an image',
    http_method: 'POST',
    path_template: '/pet/{petId}/uploadImage',
    category: 'pet',
    path: ['pet'],
    access_level: 'write',
    request_body_mode: 'binary',
    request_content_type: 'application/octet-stream',
  },
  {
    api_id: 'oa_pet_delete',
    name: 'Deletes a pet',
    http_method: 'DELETE',
    path_template: '/pet/{petId}',
    category: 'pet',
    path: ['pet'],
    access_level: 'high_risk',
    request_body_mode: 'none',
  },
  {
    api_id: 'oa_store_order',
    name: 'Place an order',
    http_method: 'POST',
    path_template: '/store/order',
    path: ['store', 'orders'],
    access_level: 'write',
    request_body_mode: 'raw',
    request_content_type: 'application/xml',
  },
]

test('deriveEndpointTreePath strips legacy synthetic 常规 folder and supports path grouping', () => {
  assert.deepEqual(deriveEndpointTreePath(SAMPLE_ENDPOINTS[0], 'tag'), ['pet'])
  assert.deepEqual(deriveEndpointTreePath(SAMPLE_ENDPOINTS[1], 'path'), ['/pet', 'uploadImage'])
  assert.deepEqual(deriveEndpointTreePath(SAMPLE_ENDPOINTS[2], 'path'), ['/pet'])
  assert.deepEqual(deriveEndpointTreePath(SAMPLE_ENDPOINTS[3], 'tag'), ['store', 'orders'])
})

test('buildOpenApiEndpointTree aggregates nested counts, risk counts, and subtree API IDs', () => {
  const tree = buildOpenApiEndpointTree(SAMPLE_ENDPOINTS, 'tag')
  assert.equal(tree.length, 2)
  const petNode = tree.find((n) => n.name === 'pet')!
  assert.equal(petNode.totalCount, 3)
  assert.deepEqual(petNode.riskCounts, { read: 1, write: 1, high_risk: 1 })
  assert.deepEqual(collectNodeApiIds(petNode), ['oa_pet_find', 'oa_pet_upload', 'oa_pet_delete'])

  const storeNode = tree.find((n) => n.name === 'store')!
  assert.equal(storeNode.totalCount, 1)
  assert.equal(storeNode.subNodes.length, 1)
  assert.equal(storeNode.subNodes[0].name, 'orders')
  assert.deepEqual(collectNodeApiIds(storeNode), ['oa_store_order'])
  assert.equal(collectAllTreeKeys(tree).length, 3)
})

test('filterOpenApiEndpoints filters by query, HTTP method, and risk level', () => {
  assert.equal(filterOpenApiEndpoints(SAMPLE_ENDPOINTS, { method: 'POST' }).length, 2)
  assert.equal(filterOpenApiEndpoints(SAMPLE_ENDPOINTS, { risk: 'high_risk' }).length, 1)
  assert.equal(filterOpenApiEndpoints(SAMPLE_ENDPOINTS, { query: 'uploadImage' }).length, 1)
  assert.equal(filterOpenApiEndpoints(SAMPLE_ENDPOINTS, { query: 'binary', method: 'POST' }).length, 1)
})

test('getBodyModeTag labels non-JSON body modes cleanly', () => {
  assert.equal(getBodyModeTag({ request_body_mode: 'binary' }), 'Binary')
  assert.equal(getBodyModeTag({ request_body_mode: 'form-data' }), 'Multipart')
  assert.equal(getBodyModeTag({ request_body_mode: 'urlencoded' }), 'Form')
  assert.equal(getBodyModeTag({ request_body_mode: 'raw', request_content_type: 'application/xml' }), 'XML')
  assert.equal(getBodyModeTag({ request_body_mode: 'json' }), null)
})
