import assert from 'node:assert/strict'
import test from 'node:test'
import {
  DEFAULT_PROGRESS_NOTIFY_SECONDS,
  formatImEventStatus,
  formatProgressNotifyBadge,
  normalizeProgressNotifySeconds,
} from '../src/lib/im-bindings.ts'

test('normalizeProgressNotifySeconds and formatProgressNotifyBadge handle defaults and bounds', () => {
  assert.equal(normalizeProgressNotifySeconds(undefined), DEFAULT_PROGRESS_NOTIFY_SECONDS)
  assert.equal(normalizeProgressNotifySeconds(''), DEFAULT_PROGRESS_NOTIFY_SECONDS)
  assert.equal(normalizeProgressNotifySeconds('bad'), DEFAULT_PROGRESS_NOTIFY_SECONDS)
  assert.equal(normalizeProgressNotifySeconds(-5), 0)
  assert.equal(normalizeProgressNotifySeconds(999), 600)
  assert.equal(normalizeProgressNotifySeconds('29.6'), 30)

  assert.equal(formatProgressNotifyBadge(0), '关闭播报')
  assert.equal(formatProgressNotifyBadge(undefined), '进度播报 25s')
  assert.equal(formatProgressNotifyBadge(45), '进度播报 45s')
})

test('formatImEventStatus formats HITL waiting states and terminal statuses', () => {
  assert.deepEqual(formatImEventStatus('waiting_approval'), { label: '等待审批', tone: 'amber' })
  assert.deepEqual(formatImEventStatus('waiting_input'), { label: '等待输入', tone: 'blue' })
  assert.deepEqual(formatImEventStatus('completed'), { label: '已完成', tone: 'emerald' })
  assert.deepEqual(formatImEventStatus('failed'), { label: '失败', tone: 'rose' })
  assert.deepEqual(formatImEventStatus('rejected'), { label: '已拒绝', tone: 'amber' })
  assert.deepEqual(formatImEventStatus('skipped'), { label: '已跳过', tone: 'slate' })
  assert.deepEqual(formatImEventStatus('accepted'), { label: '处理中', tone: 'blue' })
  assert.deepEqual(formatImEventStatus(''), { label: '未知', tone: 'slate' })
})
