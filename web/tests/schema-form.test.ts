import test from 'node:test'
import assert from 'node:assert/strict'
import {
  coerceInputNumber,
  createDefaultItemForList,
  deleteKeyAtPath,
  detectActiveVariantIndex,
  duplicateArrayItemAtPath,
  insertArrayItemAtPath,
  mergeObjectRows,
  parseEnumOptionValue,
  removeArrayItemAtPath,
  renameKeyAtPath,
  setValueAtPath,
  validateValueAgainstSchema,
} from '../src/lib/schema-form.ts'
import type { ApiField, ApiSchemaVariant } from '../src/stores/apiStore.ts'

test('parseEnumOptionValue preserves integer, float, boolean, null, and string types', () => {
  assert.strictEqual(parseEnumOptionValue('0', [0, 1, 2]), 0)
  assert.strictEqual(parseEnumOptionValue('2', [0, 1, 2]), 2)
  assert.strictEqual(parseEnumOptionValue('1.5', [0.5, 1.5]), 1.5)
  assert.strictEqual(parseEnumOptionValue('true', [true, false]), true)
  assert.strictEqual(parseEnumOptionValue('false', [true, false]), false)
  assert.strictEqual(parseEnumOptionValue('null', ['a', null]), null)
  assert.strictEqual(parseEnumOptionValue('active', ['active', 'paused']), 'active')
})

test('coerceInputNumber preserves 64-bit snowflake integers losslessly', () => {
  assert.strictEqual(coerceInputNumber('', true), undefined)
  assert.strictEqual(coerceInputNumber('42', true), 42)
  assert.strictEqual(coerceInputNumber('3.14', false), 3.14)
  assert.strictEqual(coerceInputNumber('9007199254740993123', true), '9007199254740993123')
})

test('immutable path helpers handle nested objects, nested arrays, and top-level arrays without stringifying', () => {
  const initial = {
    user: {
      name: 'alice',
      tags: ['a', 'b'],
      profile: { scores: [10, 20] },
    },
  }
  const updated = setValueAtPath(initial, ['user', 'profile', 'scores', 1], 99)
  assert.deepEqual(updated.user.profile.scores, [10, 99])
  // Original untouched
  assert.deepEqual(initial.user.profile.scores, [10, 20])

  const inserted = insertArrayItemAtPath(updated, ['user', 'tags'], 'c')
  assert.deepEqual(inserted.user.tags, ['a', 'b', 'c'])

  const duped = duplicateArrayItemAtPath(inserted, ['user', 'tags'], 1)
  assert.deepEqual(duped.user.tags, ['a', 'b', 'b', 'c'])

  const removed = removeArrayItemAtPath(duped, ['user', 'tags'], 0)
  assert.deepEqual(removed.user.tags, ['b', 'b', 'c'])

  const renamed = renameKeyAtPath(removed, ['user'], 'name', 'username')
  assert.equal(renamed.user.username, 'alice')
  assert.equal('name' in renamed.user, false)

  const deleted = deleteKeyAtPath(renamed, ['user', 'username'])
  assert.equal('username' in deleted.user, false)

  // Top-level array
  const rootArr = [{ sku: 'A', qty: 1 }]
  const nextRootArr = insertArrayItemAtPath(rootArr, [], { sku: 'B', qty: 2 })
  assert.equal(Array.isArray(nextRootArr), true)
  assert.equal(nextRootArr.length, 2)
  assert.deepEqual(setValueAtPath(nextRootArr, [1, 'qty'], 5), [
    { sku: 'A', qty: 1 },
    { sku: 'B', qty: 5 },
  ])
})

test('mergeObjectRows distinguishes omitted key vs empty string vs null and surfaces stashed custom keys', () => {
  const fields: ApiField[] = [
    { name: 'a', label: 'a', type: 'string', required: false, default: null, placeholder: '', help_text: '', aliases: [] },
    { name: 'b', label: 'b', type: 'string', required: false, default: null, placeholder: '', help_text: '', aliases: [] },
    { name: 'c', label: 'c', type: 'string', required: false, default: null, placeholder: '', help_text: '', aliases: [] },
  ]
  const obj = { a: '', b: null }
  const rows = mergeObjectRows(fields, obj, { c: 'saved', extra_old: 'x' }, [])
  const byKey = new Map(rows.map((r) => [r.key, r]))

  assert.equal(byKey.get('a')?.present, true)
  assert.strictEqual(byKey.get('a')?.value, '')
  assert.equal(byKey.get('b')?.present, true)
  assert.strictEqual(byKey.get('b')?.value, null)
  assert.equal(byKey.get('c')?.present, false)
  assert.strictEqual(byKey.get('c')?.value, 'saved')
  assert.equal(byKey.get('extra_old')?.present, false)
  assert.equal(byKey.get('extra_old')?.isCustom, true)
})

test('detectActiveVariantIndex honors discriminator mapping and structural fallback', () => {
  const variants: ApiSchemaVariant[] = [
    {
      title: 'CardPayment',
      type: 'json',
      fields: [
        { name: 'method', label: 'method', type: 'string', required: true, default: null, placeholder: '', help_text: '', aliases: [], enum: ['card'] },
        { name: 'card_last4', label: 'card_last4', type: 'string', required: true, default: null, placeholder: '', help_text: '', aliases: [] },
      ],
    },
    {
      title: 'BankPayment',
      type: 'json',
      fields: [
        { name: 'method', label: 'method', type: 'string', required: true, default: null, placeholder: '', help_text: '', aliases: [], enum: ['bank'] },
        { name: 'iban', label: 'iban', type: 'string', required: true, default: null, placeholder: '', help_text: '', aliases: [] },
      ],
    },
  ]
  const disc = {
    property_name: 'method',
    mapping: { card: '#/components/schemas/CardPayment', bank: '#/components/schemas/BankPayment' },
  }
  assert.equal(detectActiveVariantIndex({ method: 'bank', iban: 'DE123' }, variants, disc), 1)
  assert.equal(detectActiveVariantIndex({ method: 'card', card_last4: '4242' }, variants, disc), 0)
  // Fallback without discriminator
  assert.equal(detectActiveVariantIndex({ iban: 'DE999' }, variants), 1)
})

test('createDefaultItemForList builds typed object from item_schema and nested sub_fields', () => {
  const field: ApiField = {
    name: 'items',
    label: 'items',
    type: 'list',
    required: false,
    default: null,
    placeholder: '',
    help_text: '',
    aliases: [],
    item_schema: {
      type: 'json',
      struct_name: 'OrderItem',
      fields: [
        { name: 'sku', label: 'sku', type: 'string', required: true, default: null, placeholder: '', help_text: '', aliases: [] },
        { name: 'qty', label: 'qty', type: 'integer', required: true, default: 1, placeholder: '', help_text: '', aliases: [] },
      ],
    },
  }
  assert.deepEqual(createDefaultItemForList(field), { sku: '', qty: 1 })
})

test('validateValueAgainstSchema reports required, range, length, pattern, and array bounds', () => {
  const fields: ApiField[] = [
    { name: 'sku', label: 'sku', type: 'string', required: true, default: null, placeholder: '', help_text: '', aliases: [] },
    { name: 'qty', label: 'qty', type: 'integer', required: true, default: null, placeholder: '', help_text: '', aliases: [], constraints: { minimum: 1, maximum: 10 } },
    { name: 'code', label: 'code', type: 'string', required: false, default: null, placeholder: '', help_text: '', aliases: [], constraints: { pattern: '^[A-Z]+$' } },
    { name: 'tags', label: 'tags', type: 'list', required: false, default: null, placeholder: '', help_text: '', aliases: [], constraints: { minItems: 2 } },
  ]
  const issues = validateValueAgainstSchema(
    { qty: 0, code: 'bad123', tags: ['only-one'] },
    fields
  )
  const msgs = new Map(issues.map((i) => [i.pathKey, i.message]))
  assert.equal(msgs.get('sku'), '必填参数')
  assert.equal(msgs.get('qty'), '不能小于 1')
  assert.ok(msgs.get('code')?.includes('正则'))
  assert.equal(msgs.get('tags'), '至少需要 2 项')
})
