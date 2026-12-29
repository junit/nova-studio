import test from 'node:test';
import assert from 'node:assert/strict';

import {
  EXTENSION_VERSION,
  WS_AUTH_SUBPROTOCOL_PREFIX,
  WS_SUBPROTOCOL,
  buildWsSubprotocols,
  computeReconnectDelayMs,
  deriveWsUrl,
  isFatalCloseCode,
  parseKeySpec,
  parsePairingInput,
  sanitizeLogUrl,
  validateExtensionUrl,
} from '../lib/protocol.js';
import { CdpTaskEngine } from '../lib/cdp-engine.js';
import { BridgeWsClient } from '../lib/ws-client.js';

test('protocol helpers validate pairing bundles, URLs, keys, and backoff', () => {
  assert.deepEqual(buildWsSubprotocols('nbl_tok'), [
    WS_SUBPROTOCOL,
    `${WS_AUTH_SUBPROTOCOL_PREFIX}nbl_tok`,
  ]);
  assert.equal(deriveWsUrl('https://nova.example.com'), 'wss://nova.example.com/api/agent/local-browser/ws');
  assert.equal(deriveWsUrl('http://127.0.0.1:8000'), 'ws://127.0.0.1:8000/api/agent/local-browser/ws');

  const bundle = JSON.stringify({
    server: 'https://nova.example.com',
    code: 'nbp_abc123',
    exchange_url: 'https://nova.example.com/api/agent/local-browser/pair/exchange',
    ws_url: 'wss://nova.example.com/api/agent/local-browser/ws',
  });
  const parsedBundle = parsePairingInput(bundle);
  assert.equal(parsedBundle.code, 'nbp_abc123');
  assert.equal(parsedBundle.wsUrl, 'wss://nova.example.com/api/agent/local-browser/ws');

  const parsedRaw = parsePairingInput('nbp_raw', 'http://localhost:8000');
  assert.equal(parsedRaw.serverOrigin, 'http://localhost:8000');
  assert.equal(parsedRaw.wsUrl, 'ws://localhost:8000/api/agent/local-browser/ws');
  assert.throws(() => parsePairingInput('nbp_raw', ''));

  assert.equal(validateExtensionUrl('http://192.168.1.5:8080/home'), 'http://192.168.1.5:8080/home');
  for (const bad of [
    'chrome://settings',
    'edge://extensions',
    'file:///etc/passwd',
    'javascript:alert(1)',
    'data:text/html,hi',
    'chrome-extension://abc/popup.html',
    'https://user:pass@example.com/',
  ]) {
    assert.throws(() => validateExtensionUrl(bad), `expected reject: ${bad}`);
  }

  assert.equal(
    sanitizeLogUrl('https://example.com/api?token=secret123&page=2#hash'),
    'https://example.com/api?token=%5BREDACTED%5D&page=2',
  );
  assert.equal(sanitizeLogUrl('data:image/png;base64,AAAA'), 'data:[omitted]');

  const enter = parseKeySpec('Enter');
  assert.equal(enter.key, 'Enter');
  assert.equal(enter.windowsVirtualKeyCode, 13);
  const ctrlA = parseKeySpec('Ctrl+A');
  assert.equal(ctrlA.key, 'a');
  assert.equal(ctrlA.code, 'KeyA');
  assert.equal(ctrlA.modifiers, 2);
  assert.equal(ctrlA.text, '');

  assert.equal(computeReconnectDelayMs(0), 1000);
  assert.equal(computeReconnectDelayMs(3), 8000);
  assert.equal(computeReconnectDelayMs(20), 30000);
  assert.equal(isFatalCloseCode(4401), true);
  assert.equal(isFatalCloseCode(4409), true);
  assert.equal(isFatalCloseCode(1006), false);
});

function createMockChrome() {
  let nextTabId = 10;
  const tabs = new Map([[1, { id: 1, windowId: 100, url: 'https://user-private.example/', title: 'Private', status: 'complete' }]]);
  const cdpCalls = [];
  const events = [];
  const evalResults = new Map();
  const mock = {
    cdpCalls,
    events,
    tabs,
    setEvalResult(match, val) {
      evalResults.set(match, val);
    },
    chromeApi: {
      tabs: {
        async create({ url }) {
          const id = nextTabId++;
          const tab = { id, windowId: 101, url, title: 'Task Page', status: 'complete' };
          tabs.set(id, tab);
          return tab;
        },
        async get(tabId) {
          const t = tabs.get(tabId);
          if (!t) throw new Error('Tab not found');
          return { ...t };
        },
        async update(tabId, patch) {
          const t = tabs.get(tabId);
          Object.assign(t, patch);
          return { ...t };
        },
        async remove(tabId) {
          tabs.delete(tabId);
        },
      },
      windows: {
        async update(windowId, patch) {
          cdpCalls.push({ method: 'windows.update', windowId, patch });
          return { id: windowId, ...patch };
        },
      },
      debugger: {
        async attach(target, version) {
          assert.notEqual(target.tabId, 1, 'must never attach to pre-existing user tab');
          cdpCalls.push({ method: 'debugger.attach', tabId: target.tabId, version });
        },
        async detach(target) {
          cdpCalls.push({ method: 'debugger.detach', tabId: target.tabId });
        },
        async sendCommand(target, method, params = {}) {
          cdpCalls.push({ tabId: target.tabId, method, params });
          if (method === 'Runtime.evaluate') {
            const expr = String(params.expression || '');
            for (const [needle, value] of evalResults.entries()) {
              if (expr.includes(needle)) {
                return { result: { value } };
              }
            }
            if (expr.includes('location.href')) {
              return { result: { value: { url: tabs.get(target.tabId)?.url || '', title: 'Mock Title' } } };
            }
            return { result: { value: true } };
          }
          if (method === 'Page.captureScreenshot') {
            return { data: Buffer.from(params.format === 'jpeg' ? 'JPG' : 'PNG').toString('base64') };
          }
          return {};
        },
      },
    },
  };
  return mock;
}

test('CdpTaskEngine isolates task tabs and executes all 12 RPC actions', async () => {
  const mock = createMockChrome();
  const engine = new CdpTaskEngine({
    chromeApi: mock.chromeApi,
    settleMs: 0,
    onTaskEvent: (sk, ev, extra) => mock.events.push({ sk, ev, extra }),
  });

  mock.setEvalResult('[可交互元素索引]', {
    url: 'http://192.168.1.5:8080/home',
    title: 'OA 后台',
    content: '正文\n\n[可交互元素索引]\n- [e1] <button> 提交',
    refs: [{ ref: 'e1', tag: 'button', role: 'button', text: '提交', href: '' }],
  });
  mock.setEvalResult('rect.left + rect.width / 2', {
    ref: 'e1',
    tag: 'button',
    role: 'button',
    text: '提交',
    href: '',
    x: 120,
    y: 240,
    width: 80,
    height: 32,
    url: 'http://192.168.1.5:8080/home',
    title: 'OA 后台',
  });
  mock.setEvalResult('HTMLInputElement.prototype', {
    ok: true,
    url: 'http://192.168.1.5:8080/home',
    title: 'OA 后台',
  });
  mock.setEvalResult('scroll_height', {
    url: 'http://192.168.1.5:8080/home',
    title: 'OA 后台',
    direction: 'down',
    amount: 500,
    scroll_y: 500,
    scroll_height: 2000,
    viewport_height: 800,
  });

  const opened = await engine.dispatchRpc('bot_a', 'open', { url: 'http://192.168.1.5:8080/home' });
  assert.equal(opened.status, 200);
  const snap = await engine.dispatchRpc('bot_a', 'snapshot', { max_chars: 4000 });
  assert.equal(snap.refs.length, 1);

  const info = await engine.dispatchRpc('bot_a', 'inspect_element', { ref: 'e1' });
  assert.equal(info.text, '提交');

  const shotPng = await engine.dispatchRpc('bot_a', 'screenshot', { format: 'png', highlight_ref: 'e1' });
  assert.equal(shotPng.format, 'png');
  assert.equal(shotPng.size, 3);
  assert.ok(mock.cdpCalls.some((c) => c.method === 'Runtime.evaluate' && String(c.params?.expression).includes('4px solid #ef4444')));

  const shotJpg = await engine.dispatchRpc('bot_a', 'screenshot', { format: 'jpeg', quality: 65 });
  assert.equal(shotJpg.format, 'jpeg');

  assert.equal((await engine.dispatchRpc('bot_a', 'click', { ref: 'e1' })).clicked, 'e1');
  assert.equal((await engine.dispatchRpc('bot_a', 'type', { ref: 'e1', text: 'hello', submit: true })).submitted, true);
  assert.equal((await engine.dispatchRpc('bot_a', 'press', { key: 'Ctrl+A', ref: 'e1' })).pressed, 'Ctrl+A');
  assert.equal((await engine.dispatchRpc('bot_a', 'scroll', { direction: 'down', amount: 500 })).scroll_y, 500);

  const tabId = engine.listTasks()[0].tab_id;
  engine.handleDebuggerEvent({ tabId }, 'Runtime.consoleAPICalled', {
    type: 'error',
    args: [{ value: 'Boom!' }],
  });
  engine.handleDebuggerEvent({ tabId }, 'Network.requestWillBeSent', {
    requestId: 'r1',
    type: 'XHR',
    request: { method: 'GET', url: 'https://oa.corp/api?token=topsecret' },
  });
  engine.handleDebuggerEvent({ tabId }, 'Network.responseReceived', {
    requestId: 'r1',
    type: 'XHR',
    response: { status: 500, url: 'https://oa.corp/api?token=topsecret' },
  });

  const logs = await engine.dispatchRpc('bot_a', 'console_logs', { level: 'error' });
  assert.equal(logs.error_count, 1);
  assert.equal(logs.entries[0].text, 'Boom!');

  const net = await engine.dispatchRpc('bot_a', 'network_logs', { status: 'failed' });
  assert.equal(net.failed_count, 1);
  assert.ok(net.entries[0].url.includes('%5BREDACTED%5D'));

  assert.equal((await engine.dispatchRpc('bot_a', 'focus', {})).focused, true);
  assert.equal((await engine.dispatchRpc('bot_a', 'close_task', {})).closed, true);
  assert.equal(engine.listTasks().length, 0);
  assert.ok(mock.tabs.has(1), 'pre-existing user tab must stay untouched');
});

test('BridgeWsClient handles handshake, RPC, control, revoked 4401, and backoff reconnect', async () => {
  const instances = [];
  class FakeWebSocket {
    constructor(url, protocols) {
      this.url = url;
      this.protocols = protocols;
      this.readyState = 0;
      this.sent = [];
      instances.push(this);
    }
    send(raw) {
      this.sent.push(JSON.parse(raw));
    }
    close(code = 1000, reason = '') {
      this.readyState = 3;
      this.onclose?.({ code, reason });
    }
    open() {
      this.readyState = 1;
      this.onopen?.({});
    }
    receive(obj) {
      this.onmessage?.({ data: JSON.stringify(obj) });
    }
  }

  let revokedCalled = false;
  const controlEvents = [];
  const client = new BridgeWsClient({
    WebSocketImpl: FakeWebSocket,
    getConfig: async () => ({ wsUrl: 'wss://nova.test/api/agent/local-browser/ws', deviceToken: 'nbl_secret' }),
    onRpc: async (_sk, method) => {
      if (method === 'fail') throw new Error('boom');
      return { echoed: method };
    },
    onTaskControl: (sk, act) => controlEvents.push([sk, act]),
    onRevoked: () => { revokedCalled = true; },
    browserName: 'Chrome 135',
  });

  await client.connect();
  const ws = instances[0];
  assert.deepEqual(ws.protocols, [WS_SUBPROTOCOL, `${WS_AUTH_SUBPROTOCOL_PREFIX}nbl_secret`]);
  ws.open();
  assert.equal(ws.sent[0].type, 'hello');
  assert.equal(ws.sent[0].extension_version, EXTENSION_VERSION);

  ws.receive({ type: 'hello_ack', heartbeat_interval_ms: 15000 });
  assert.equal(client.state, 'connected');

  ws.receive({ type: 'task_control', session_key: 'bot1', action: 'pause' });
  assert.deepEqual(controlEvents, [['bot1', 'pause']]);

  ws.receive({ type: 'rpc_request', req_id: 'r1', session_key: 'bot1', method: 'focus', params: {} });
  ws.receive({ type: 'rpc_request', req_id: 'r2', session_key: 'bot1', method: 'fail', params: {} });
  await new Promise((r) => setTimeout(r, 20));
  assert.deepEqual(ws.sent.slice(1), [
    { type: 'rpc_response', req_id: 'r1', ok: true, data: { echoed: 'focus' } },
    { type: 'rpc_response', req_id: 'r2', ok: false, error: 'boom' },
  ]);

  // Transient disconnect schedules reconnect
  ws.close(1006, 'network lost');
  assert.equal(client.state, 'reconnecting');
  assert.ok(client.reconnectTimer !== null);
  clearTimeout(client.reconnectTimer);
  client.reconnectTimer = null;

  // Fatal 4401 stops retries and invokes onRevoked
  await client.connect();
  const ws2 = instances[1];
  ws2.open();
  ws2.close(4401, 'revoked');
  assert.equal(client.state, 'revoked');
  assert.equal(revokedCalled, true);
  assert.equal(client.reconnectTimer, null);
});
