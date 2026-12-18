import test from 'node:test'
import assert from 'node:assert/strict'
import {
  buildDefaultDebugArgs,
  buildExampleSchema,
  deriveSkillNameFromFilename,
  formatJsonSchemaText,
  inferSchemaFromPythonCode,
  SCRIPT_SKILL_BUILTINS,
  SCRIPT_SKILL_TEMPLATES,
  validateScriptSkillName,
} from '../src/lib/script-skill-helpers.ts'

test('inferSchemaFromPythonCode extracts typed, optional, and multi-line parameters for both formats', () => {
  const code = `
def helper(x):
    return x

def execute(
    domain: str,
    limit: int = 20,
    enabled: bool = True,
    tags: list[str] = [],
    *args,
    **kwargs,
) -> dict:
    return {"domain": domain, "limit": limit}
`
  const descMap = inferSchemaFromPythonCode(code, 'description-map')
  assert.equal(descMap.paramsCount, 4)
  assert.deepEqual(descMap.schema, {
    domain: '参数 domain (string，必填)',
    limit: '参数 limit (integer，可选，默认 20)',
    enabled: '参数 enabled (boolean，可选，默认 True)',
    tags: '参数 tags (array，可选，默认 [])',
  })

  const jsonSchema = inferSchemaFromPythonCode(code, 'json-schema-2020-12')
  assert.equal(jsonSchema.paramsCount, 4)
  assert.deepEqual(jsonSchema.schema, {
    type: 'object',
    properties: {
      domain: { type: 'string', description: '参数 domain' },
      limit: { type: 'integer', description: '参数 limit', default: 20 },
      enabled: { type: 'boolean', description: '参数 enabled', default: true },
      tags: { type: 'array', description: '参数 tags', default: [] },
    },
    required: ['domain'],
    additionalProperties: false,
  })
})

test('inferSchemaFromPythonCode handles execute(**kwargs) without named parameters gracefully', () => {
  const code = 'def execute(**kwargs):\n    return kwargs\n'
  assert.deepEqual(inferSchemaFromPythonCode(code, 'description-map'), { schema: {}, paramsCount: 0 })
  assert.deepEqual(inferSchemaFromPythonCode(code, 'json-schema-2020-12'), {
    schema: { type: 'object', properties: {}, additionalProperties: true },
    paramsCount: 0,
  })
})

test('buildDefaultDebugArgs generates runnable JSON arguments for both schema formats', () => {
  const descArgs = buildDefaultDebugArgs(JSON.stringify({ domain: '域名', region: '地域' }), 'description-map')
  assert.deepEqual(JSON.parse(descArgs), { domain: '', region: '' })

  const schemaArgs = buildDefaultDebugArgs(
    JSON.stringify({
      type: 'object',
      properties: {
        domain: { type: 'string' },
        limit: { type: 'integer', default: 50 },
        dry_run: { type: 'boolean' },
        filters: { type: 'array' },
      },
    }),
    'json-schema-2020-12',
  )
  assert.deepEqual(JSON.parse(schemaArgs), {
    domain: '',
    limit: 50,
    dry_run: false,
    filters: [],
  })

  assert.equal(buildDefaultDebugArgs('{broken json', 'description-map'), '{}')
  assert.equal(buildDefaultDebugArgs('[]', 'json-schema-2020-12'), '{}')
})

test('validateScriptSkillName, deriveSkillNameFromFilename, and formatJsonSchemaText enforce valid contracts', () => {
  assert.equal(validateScriptSkillName('query_live_2026').valid, true)
  assert.equal(validateScriptSkillName('').valid, false)
  assert.equal(validateScriptSkillName('bad-name').valid, false)

  assert.equal(deriveSkillNameFromFilename('/tmp/my-skill.report.py'), 'my_skill_report')
  assert.equal(deriveSkillNameFromFilename('check_streams.py'), 'check_streams')
  assert.equal(deriveSkillNameFromFilename('---.py'), '')

  assert.equal(formatJsonSchemaText('{"b":2,"a":1}'), '{\n  "b": 2,\n  "a": 1\n}')
  assert.throws(() => formatJsonSchemaText('[]'), /JSON 对象/)
  assert.throws(() => formatJsonSchemaText('{bad'), /JSON 对象/)

  assert.ok(SCRIPT_SKILL_TEMPLATES.length >= 3)
  assert.ok(SCRIPT_SKILL_BUILTINS.some((b) => b.name === 'cloud_call'))
  assert.equal((buildExampleSchema('json-schema-2020-12') as { type: string }).type, 'object')
})
