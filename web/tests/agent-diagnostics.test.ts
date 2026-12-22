import test from 'node:test'
import assert from 'node:assert/strict'
import { formatMessageDiagnostics } from '../src/lib/agent-diagnostics.ts'

test('formatMessageDiagnostics prefers persisted_message_id and includes bot/run/model/status', () => {
  const text = formatMessageDiagnostics({
    botId: 'bot_bot_1994',
    botName: '信息收集助手',
    messageId: 'temp-client-id',
    persistedMessageId: 'msg-1797921023594-f4e601',
    runId: 'run_bot_bot_1994_abc123',
    model: 'zhipu/glm-5.3-flash',
    streamStatus: 'error',
    timestamp: '2026-12-22T06:30:23Z',
  })
  assert.equal(
    text,
    'bot=bot_bot_1994 (信息收集助手) | msg=msg-1797921023594-f4e601 | run=run_bot_bot_1994_abc123 | model=zhipu/glm-5.3-flash | status=error | time=2026-12-22T06:30:23Z',
  )
})

test('formatMessageDiagnostics falls back to messageId and omits done status and missing fields', () => {
  const text = formatMessageDiagnostics({
    botId: 'default_assistant',
    messageId: 'msg-local-1',
    streamStatus: 'done',
  })
  assert.equal(text, 'bot=default_assistant | msg=msg-local-1')
})
