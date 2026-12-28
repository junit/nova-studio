import assert from 'node:assert/strict'
import { describe, it } from 'node:test'

import {
  applySecureFormResolution,
  canSubmitSecureForm,
  closePendingSecureForms,
  receiveSecureForm,
  SECURE_FORM_STATUS_LABELS,
  targetKindLabel,
  upsertSecureForm,
} from '../src/lib/agent-secure-forms.ts'

describe('agent-secure-forms helpers', () => {
  it('normalizes valid secure_form_required payload and rejects invalid payloads', () => {
    assert.equal(receiveSecureForm(null), null)
    assert.equal(receiveSecureForm({ form_id: 'sform_1', fields: [] }), null)

    const card = receiveSecureForm(
      {
        form_id: 'sform_abc',
        run_id: 'run_1',
        title: '配置技能环境变量',
        target_kind: 'skill_env',
        target_id: 'asset_99',
        timeout_seconds: 120,
        status: 'pending',
        fields: [
          { name: 'API_TOKEN', label: 'API Token', required: true, secret: true },
          { name: 'REGION', label: '区域', required: false, secret: false },
        ],
      },
      1000,
    )
    assert.ok(card)
    assert.equal(card.form_id, 'sform_abc')
    assert.equal(card.target_kind, 'skill_env')
    assert.equal(card.deadline, 121_000)
    assert.equal(card.fields.length, 2)
    assert.equal(card.fields[0].secret, true)
    assert.equal(card.fields[1].required, false)
    assert.equal(targetKindLabel(card.target_kind), '技能环境变量')
    assert.equal(targetKindLabel('mcp_secret'), 'MCP 个人凭据')
    assert.equal(targetKindLabel('bot_secret'), '会话加密密钥')
    assert.equal(SECURE_FORM_STATUS_LABELS.submitted, '已加密保存')
  })

  it('validates submission drafts strictly against required fields', () => {
    const fields = [
      { name: 'API_TOKEN', label: 'API Token', required: true, secret: true },
      { name: 'EXTRA', label: '备注', required: false, secret: false },
    ]
    assert.equal(canSubmitSecureForm({}, fields), false)
    assert.equal(canSubmitSecureForm({ API_TOKEN: '   ' }, fields), false)
    assert.equal(canSubmitSecureForm({ API_TOKEN: 'sk-123' }, fields), true)
    assert.equal(
      canSubmitSecureForm({ EXTRA: 'x' }, [{ name: 'EXTRA', label: '备注', required: false, secret: false }]),
      true,
    )
    assert.equal(
      canSubmitSecureForm({}, [{ name: 'EXTRA', label: '备注', required: false, secret: false }]),
      false,
    )
  })

  it('upserts, resolves, and closes pending forms without carrying secrets', () => {
    const form = receiveSecureForm({
      form_id: 'sform_1',
      title: '凭据',
      target_kind: 'bot_secret',
      fields: [{ name: 'TOKEN', label: 'Token' }],
    })!
    const list1 = upsertSecureForm(undefined, form)
    assert.equal(list1.length, 1)
    const resolved = applySecureFormResolution(form, { status: 'submitted', saved_fields: ['TOKEN'] })
    assert.equal(resolved.status, 'submitted')
    assert.deepEqual(resolved.saved_fields, ['TOKEN'])
    const list2 = upsertSecureForm(list1, resolved)
    assert.equal(list2.length, 1)
    assert.equal(list2[0].status, 'submitted')

    const closed = closePendingSecureForms([form], 'cancelled')
    assert.ok(closed)
    assert.equal(closed[0].status, 'cancelled')
  })
})
