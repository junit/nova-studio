import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  canCancelSubagent,
  canSteerSubagent,
  filterSubagentJobs,
  formatSubagentDuration,
  formatSubagentTokens,
  getSubagentDisplayTitle,
  getSubagentStatusMeta,
  isSubagentActive,
  summarizeSubagentCounts,
  validateSteerMessage,
  type BackgroundSubagentJob,
} from '../src/lib/subagents.ts'

function makeJob(overrides: Partial<BackgroundSubagentJob> = {}): BackgroundSubagentJob {
  return {
    job_id: 'bgsub_001',
    parent_bot_id: 'bot_parent',
    parent_run_id: 'run_parent',
    target_bot_id: 'bot_worker',
    role_name: '运维巡检员',
    is_ephemeral: false,
    task: '检查集群节点状态',
    status: 'queued',
    child_status: '',
    delegation_id: '',
    result_text: '',
    parsed_output: null,
    artifacts: [],
    token_usage: {},
    error_message: '',
    worker_id: '',
    heartbeat_at: 0,
    created_at: 1000,
    started_at: 0,
    finished_at: 0,
    updated_at: 1000,
    ...overrides,
  }
}

test('getSubagentStatusMeta covers all canonical statuses, waiting_approval, normalization, and fallback', () => {
  assert.deepEqual(getSubagentStatusMeta('queued'), {
    label: '排队中',
    tone: 'amber',
    isActive: true,
    isWaitingApproval: false,
  })
  assert.deepEqual(getSubagentStatusMeta('running'), {
    label: '运行中',
    tone: 'blue',
    isActive: true,
    isWaitingApproval: false,
  })
  assert.deepEqual(getSubagentStatusMeta('  RUNNING ', 'WAITING_APPROVAL'), {
    label: '等待审批',
    tone: 'amber',
    isActive: true,
    isWaitingApproval: true,
  })
  assert.deepEqual(getSubagentStatusMeta('completed'), {
    label: '已完成',
    tone: 'emerald',
    isActive: false,
    isWaitingApproval: false,
  })
  assert.deepEqual(getSubagentStatusMeta('failed'), {
    label: '失败',
    tone: 'red',
    isActive: false,
    isWaitingApproval: false,
  })
  assert.deepEqual(getSubagentStatusMeta('interrupted'), {
    label: '已中断',
    tone: 'red',
    isActive: false,
    isWaitingApproval: false,
  })
  assert.deepEqual(getSubagentStatusMeta('cancelled'), {
    label: '已取消',
    tone: 'slate',
    isActive: false,
    isWaitingApproval: false,
  })
  assert.deepEqual(getSubagentStatusMeta('custom_state'), {
    label: 'custom_state',
    tone: 'slate',
    isActive: false,
    isWaitingApproval: false,
  })
  assert.deepEqual(getSubagentStatusMeta(''), {
    label: '未知',
    tone: 'slate',
    isActive: false,
    isWaitingApproval: false,
  })
})

test('isSubagentActive, canSteerSubagent, and canCancelSubagent gate on queued/running only', () => {
  for (const status of ['queued', 'running', ' QUEUED ', 'Running']) {
    const job = makeJob({ status })
    assert.equal(isSubagentActive(job), true)
    assert.equal(canSteerSubagent(job), true)
    assert.equal(canCancelSubagent(job), true)
  }
  for (const status of ['completed', 'failed', 'cancelled', 'interrupted', 'unknown']) {
    const job = makeJob({ status })
    assert.equal(isSubagentActive(job), false)
    assert.equal(canSteerSubagent(job), false)
    assert.equal(canCancelSubagent(job), false)
  }
})

test('filterSubagentJobs and summarizeSubagentCounts handle mixed statuses including waiting_approval', () => {
  const jobs = [
    makeJob({ job_id: '1', status: 'queued' }),
    makeJob({ job_id: '2', status: 'running' }),
    makeJob({ job_id: '3', status: 'running', child_status: 'waiting_approval' }),
    makeJob({ job_id: '4', status: 'completed' }),
    makeJob({ job_id: '5', status: 'failed' }),
    makeJob({ job_id: '6', status: 'cancelled' }),
    makeJob({ job_id: '7', status: 'interrupted' }),
  ]

  assert.equal(filterSubagentJobs(jobs, 'all').length, 7)
  assert.deepEqual(filterSubagentJobs(jobs, 'active').map((j) => j.job_id), ['1', '2', '3'])
  assert.deepEqual(filterSubagentJobs(jobs, 'running').map((j) => j.job_id), ['2', '3'])
  assert.deepEqual(filterSubagentJobs(jobs, 'interrupted').map((j) => j.job_id), ['7'])

  assert.deepEqual(summarizeSubagentCounts(jobs), {
    total: 7,
    active: 3,
    queued: 1,
    running: 2,
    waitingApproval: 1,
    completed: 1,
    failed: 1,
    cancelled: 1,
    interrupted: 1,
  })
})

test('formatSubagentDuration formats sub-second, seconds, minutes, hours, active jobs, and invalid timestamps', () => {
  assert.equal(formatSubagentDuration(makeJob({ status: 'completed', created_at: 0, started_at: 0, finished_at: 0 })), '—')
  assert.equal(formatSubagentDuration(makeJob({ status: 'completed', created_at: 100, started_at: 100, finished_at: 0 })), '—')
  assert.equal(formatSubagentDuration(makeJob({ status: 'completed', created_at: 100, started_at: 100, finished_at: 90 })), '—')
  assert.equal(formatSubagentDuration(makeJob({ status: 'completed', started_at: 100, finished_at: 100.4 })), '<1s')
  assert.equal(formatSubagentDuration(makeJob({ status: 'completed', started_at: 100, finished_at: 142.3 })), '42s')
  assert.equal(formatSubagentDuration(makeJob({ status: 'completed', started_at: 100, finished_at: 225 })), '2m 05s')
  assert.equal(formatSubagentDuration(makeJob({ status: 'completed', started_at: 100, finished_at: 7420 })), '2h 02m')
  assert.equal(formatSubagentDuration(makeJob({ status: 'running', created_at: 100, started_at: 110, finished_at: 0 }), 175), '1m 05s')
  assert.equal(formatSubagentDuration(makeJob({ status: 'queued', created_at: 100, started_at: 0, finished_at: 0 }), 112), '12s')
})

test('formatSubagentTokens formats empty, total-only, and prompt/completion fallbacks', () => {
  assert.equal(formatSubagentTokens(null), null)
  assert.equal(formatSubagentTokens(undefined), null)
  assert.equal(formatSubagentTokens({}), null)
  assert.equal(formatSubagentTokens({ total_tokens: 0, prompt_tokens: 0, completion_tokens: 0 }), null)
  assert.equal(formatSubagentTokens({ total_tokens: 1234 }), '1,234 tokens')
  assert.equal(
    formatSubagentTokens({ prompt_tokens: 1000, completion_tokens: 234 }),
    '1,234 tokens (输入 1,000 / 输出 234)',
  )
  assert.equal(
    formatSubagentTokens({ total_tokens: 1500, input_tokens: 900, output_tokens: 600 }),
    '1,500 tokens (输入 900 / 输出 600)',
  )
})

test('getSubagentDisplayTitle falls back from role_name to target_bot_id to job_id', () => {
  assert.equal(getSubagentDisplayTitle({ role_name: '  风控专家 ', target_bot_id: 'bot_a', job_id: 'bgsub_1' }), '风控专家')
  assert.equal(getSubagentDisplayTitle({ role_name: '   ', target_bot_id: 'bot_a', job_id: 'bgsub_1' }), 'bot_a')
  assert.equal(getSubagentDisplayTitle({ role_name: '', target_bot_id: '  ', job_id: 'bgsub_1' }), 'bgsub_1')
})

test('validateSteerMessage trims valid input and enforces non-empty and 4000-char bounds', () => {
  assert.deepEqual(validateSteerMessage(''), { ok: false, error: '请输入补充或纠偏指令' })
  assert.deepEqual(validateSteerMessage('   \n\t  '), { ok: false, error: '请输入补充或纠偏指令' })
  assert.deepEqual(validateSteerMessage('  优先排查支付节点  '), { ok: true, value: '优先排查支付节点' })
  const exactMax = 'a'.repeat(4000)
  assert.deepEqual(validateSteerMessage(exactMax), { ok: true, value: exactMax })
  assert.deepEqual(validateSteerMessage('a'.repeat(4001)), { ok: false, error: '纠偏指令长度不能超过 4000 字符' })
})
