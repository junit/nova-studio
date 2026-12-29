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
import {
  buildElementPickerExpression,
  buildFocusAndSetValueExpression,
  buildHighlightExpression,
  buildLocateRefExpression,
  buildPageFillExpression,
  buildScrollExpression,
  buildSelectOptionExpression,
  buildSnapshotExpression,
} from '../lib/dom-scripts.js';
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
  const tabs = new Map([
    [1, { id: 1, windowId: 100, url: 'https://user-private.example/', title: 'Private', status: 'complete', active: true }],
    [2, { id: 2, windowId: 100, url: 'chrome://extensions', title: 'Extensions', status: 'complete', active: false }],
  ]);
  const cdpCalls = [];
  const events = [];
  const evalResults = new Map();
  const removedTabs = [];
  const detachedTabs = [];
  const allowAttachIds = new Set();
  const historyState = {
    currentIndex: 1,
    entries: [
      { id: 101, url: 'https://example.com/page-1', title: 'Page 1' },
      { id: 102, url: 'https://example.com/page-2', title: 'Page 2' },
      { id: 103, url: 'https://example.com/page-3', title: 'Page 3' },
    ],
  };
  const mock = {
    cdpCalls,
    events,
    tabs,
    removedTabs,
    detachedTabs,
    allowAttachIds,
    historyState,
    setEvalResult(match, val) {
      evalResults.set(match, val);
    },
    chromeApi: {
      tabs: {
        async query() {
          return [...tabs.values()].map((t) => ({ ...t }));
        },
        async create({ url }) {
          const id = nextTabId++;
          const tab = { id, windowId: 101, url, title: 'Task Page', status: 'complete', active: false };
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
          removedTabs.push(tabId);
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
          if (target.tabId === 1 && !allowAttachIds.has(1)) {
            assert.fail('must never attach to pre-existing user tab without explicit borrow test');
          }
          cdpCalls.push({ method: 'debugger.attach', tabId: target.tabId, version });
        },
        async detach(target) {
          detachedTabs.push(target.tabId);
          cdpCalls.push({ method: 'debugger.detach', tabId: target.tabId });
        },
        async sendCommand(target, method, params = {}) {
          cdpCalls.push({ tabId: target.tabId, method, params });
          if (method === 'Page.getNavigationHistory') {
            return { ...historyState, entries: historyState.entries.map((e) => ({ ...e })) };
          }
          if (method === 'Page.navigateToHistoryEntry') {
            const idx = historyState.entries.findIndex((e) => e.id === params.entryId);
            if (idx >= 0) {
              historyState.currentIndex = idx;
              const t = tabs.get(target.tabId);
              if (t) {
                t.url = historyState.entries[idx].url;
                t.title = historyState.entries[idx].title;
              }
            }
            return {};
          }
          if (method === 'Runtime.evaluate') {
            const expr = String(params.expression || '');
            for (const [needle, value] of evalResults.entries()) {
              if (expr.includes(needle)) {
                return { result: { value } };
              }
            }
            if (expr.includes('location.href')) {
              return { result: { value: { url: tabs.get(target.tabId)?.url || '', title: tabs.get(target.tabId)?.title || 'Mock Title' } } };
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

  // Server restart close(1012) resets backoff and reconnects fast without incrementing attempt
  await client.connect();
  const wsRestart = instances[1];
  wsRestart.open();
  client.attempt = 4;
  wsRestart.close(1012, 'server restart');
  assert.equal(client.state, 'reconnecting');
  assert.equal(client.attempt, 0);
  assert.ok(client.reconnectTimer !== null);
  clearTimeout(client.reconnectTimer);
  client.reconnectTimer = null;

  // Fatal 4401 stops retries and invokes onRevoked
  await client.connect();
  const ws2 = instances[2];
  ws2.open();
  ws2.close(4401, 'revoked');
  assert.equal(client.state, 'revoked');
  assert.equal(revokedCalled, true);
  assert.equal(client.reconnectTimer, null);
});

test('V2 multi-tab management, ironclad non-destructive borrow, hover/select/navigate, and iframe/shadowDOM scripts', async () => {
  assert.equal(EXTENSION_VERSION, '0.3.0');

  // Script syntax & deep traversal checks
  const snapExpr = buildSnapshotExpression(6000);
  const locExpr = buildLocateRefExpression('e2');
  const hlExpr = buildHighlightExpression('e2', true);
  const focusExpr = buildFocusAndSetValueExpression('e2', 'abc');
  const scrollExpr = buildScrollExpression('down', 300, 'e2');
  const selectExpr = buildSelectOptionExpression('e2', ['prod']);
  for (const expr of [snapExpr, locExpr, hlExpr, focusExpr, scrollExpr, selectExpr]) {
    assert.doesNotThrow(() => new Function(`return (${expr})`), 'expression must be valid JS');
  }
  assert.ok(snapExpr.includes('shadowRoot') && snapExpr.includes('contentDocument'));
  assert.ok(locExpr.includes('findDeepWithChain') && locExpr.includes('offsetX += fRect.left'));
  assert.ok(selectExpr.includes('contentDocument') && selectExpr.includes("new Ev('change'"));

  const mock = createMockChrome();
  const engine = new CdpTaskEngine({
    chromeApi: mock.chromeApi,
    settleMs: 0,
    onTaskEvent: (sk, ev, extra) => mock.events.push({ sk, ev, extra }),
  });

  mock.setEvalResult('rect.left + rect.width / 2', {
    ref: 'e1',
    tag: 'select',
    role: 'select',
    text: '环境',
    href: '',
    x: 200,
    y: 300,
    width: 120,
    height: 36,
    in_iframe: true,
    url: 'https://example.com/page-2',
    title: 'Page 2',
  });
  mock.setEvalResult('目标元素不是下拉框', {
    ok: true,
    selected: ['prod'],
    url: 'https://example.com/page-2',
    title: 'Page 2',
  });

  // Create task A owned tab and task B owned tab
  const createdA = await engine.dispatchRpc('bot_a', 'tab_create', { url: 'https://example.com/page-2' });
  const createdB = await engine.dispatchRpc('bot_b', 'tab_create', { url: 'https://other.example/' });
  assert.equal(createdA.owned, true);
  assert.equal(createdA.borrowed, false);

  // tab_list filters out task B's tab and classifies borrowability accurately
  const listed = await engine.dispatchRpc('bot_a', 'tab_list', { scope: 'all' });
  const byId = new Map(listed.tabs.map((t) => [t.tab_id, t]));
  assert.equal(byId.has(createdB.tab_id), false, 'must hide other task tabs');
  assert.equal(byId.get(1).borrowable, true);
  assert.equal(byId.get(2).borrowable, false, 'chrome:// tab must not be borrowable');
  assert.equal(byId.get(createdA.tab_id).owned, true);

  // tab_select rejects unborrowed user tab
  await assert.rejects(
    () => engine.dispatchRpc('bot_a', 'tab_select', { tab_id: 1 }),
    /不属于当前 AI 任务/,
  );

  // Cannot borrow chrome:// tab
  await assert.rejects(
    () => engine.dispatchRpc('bot_a', 'tab_borrow', { tab_id: 2 }),
    /禁止访问非 HTTP\/HTTPS/,
  );

  // hover / select / navigate_history work on owned tab
  assert.equal((await engine.dispatchRpc('bot_a', 'hover', { ref: 'e1' })).hovered, 'e1');
  assert.deepEqual((await engine.dispatchRpc('bot_a', 'select', { ref: 'e1', values: ['prod'] })).selected, ['prod']);
  assert.equal((await engine.dispatchRpc('bot_a', 'navigate_history', { action: 'back' })).url, 'https://example.com/page-1');
  assert.equal((await engine.dispatchRpc('bot_a', 'navigate_history', { action: 'forward' })).url, 'https://example.com/page-2');
  assert.equal((await engine.dispatchRpc('bot_a', 'navigate_history', { action: 'reload' })).action, 'reload');

  // Borrow user tab 1 -> tab_close MUST refuse -> tab_return detaches ONLY (never removes tab 1)
  mock.allowAttachIds.add(1);
  const borrowed = await engine.dispatchRpc('bot_a', 'tab_borrow', { tab_id: 1 });
  assert.equal(borrowed.borrowed, true);
  assert.equal(borrowed.owned, false);
  assert.equal(engine.listTasks().find((t) => t.session_key === 'bot_a').borrowed, true);
  assert.equal(engine.listTasks().find((t) => t.session_key === 'bot_a').tab_count, 2);

  await assert.rejects(
    () => engine.dispatchRpc('bot_a', 'tab_close', { tab_id: 1 }),
    /禁止直接关闭/,
  );
  assert.ok(mock.tabs.has(1), 'borrowed tab must never be removed by tab_close');

  const ret = await engine.dispatchRpc('bot_a', 'tab_return', { tab_id: 1 });
  assert.equal(ret.returned, true);
  assert.equal(ret.has_active_tab, true);
  assert.ok(mock.tabs.has(1), 'borrowed tab must remain open after tab_return');
  assert.ok(mock.detachedTabs.includes(1));
  assert.equal(mock.removedTabs.includes(1), false);

  // Borrow again then stopTask -> owned tab removed, borrowed tab PRESERVED!
  await engine.dispatchRpc('bot_a', 'tab_borrow', { tab_id: 1 });
  await engine.stopTask('bot_a');
  assert.ok(mock.tabs.has(1), 'borrowed tab must NEVER be closed on stopTask');
  assert.equal(mock.removedTabs.includes(1), false);
  assert.equal(mock.removedTabs.includes(createdA.tab_id), true, 'owned tab should be closed on stopTask');
  assert.ok(mock.events.some((e) => e.ev === 'tab_borrowed'));
  assert.ok(mock.events.some((e) => e.ev === 'tab_returned'));
});

test('V3 non-blocking page_action RPCs attach ephemerally, block passwords, and never close user tabs', async () => {
  const fillExpr = buildPageFillExpression([
    { target: 'email', value: 'a@example.com' },
    { target: 'pwd', value: 'secret' },
  ]);
  const pickExpr = buildElementPickerExpression('请选择按钮', 12000);
  assert.doesNotThrow(() => new Function(`return (${fillExpr})`));
  assert.doesNotThrow(() => new Function(`return (${pickExpr})`));
  assert.ok(fillExpr.includes('SENSITIVE_AUTOCOMPLETE_RE') && fillExpr.includes('browser_fill_secret'));
  assert.ok(pickExpr.includes('data-nova-picker-cancel') && pickExpr.includes('Escape'));

  const mock = createMockChrome();
  const baseQuery = mock.chromeApi.tabs.query;
  mock.chromeApi.tabs.query = async (queryInfo = {}) => {
    const all = await baseQuery(queryInfo);
    if (queryInfo.active) {
      return all.filter((t) => t.id === 1);
    }
    return all;
  };
  mock.allowAttachIds.add(1);
  const attachCalls = [];
  const baseAttach = mock.chromeApi.debugger.attach;
  mock.chromeApi.debugger.attach = async (target, version) => {
    attachCalls.push(target.tabId);
    return baseAttach(target, version);
  };
  mock.setEvalResult('filled_count', {
    url: 'https://example.com/form',
    title: 'Form',
    filled_count: 1,
    total: 2,
    results: [
      { target: 'email', ok: true, tag: 'input', matched_label: '邮箱' },
      { target: 'pwd', ok: false, blocked: true, tag: 'input', error: '禁止通过 page_action 填写密码或支付敏感输入框，请使用 browser_fill_secret' },
    ],
  });
  mock.setEvalResult('data-nova-picker-cancel', {
    picked: true,
    url: 'https://example.com/form',
    title: 'Form',
    element: { tag: 'button', text: '提交', selector: '#submit-btn', rect: { x: 10, y: 20, width: 80, height: 32 } },
  });

  const engine = new CdpTaskEngine({ chromeApi: mock.chromeApi, settleMs: 0 });

  // 1. Active tab discovery MUST NOT attach debugger.
  const activeInfo = await engine.dispatchRpc('bot_pa', 'page_action_active_tab', {});
  assert.equal(activeInfo.tab_id, 1);
  assert.equal(activeInfo.in_task, false);
  assert.equal(attachCalls.length, 0);

  // 2. page_action_read attaches ephemerally, detaches automatically, and keeps tab open.
  const readRes = await engine.dispatchRpc('bot_pa', 'page_action_read', { max_chars: 4000 });
  assert.equal(readRes.tab_id, 1);
  assert.ok(mock.detachedTabs.includes(1));
  assert.ok(mock.tabs.has(1));

  // 3. Rejects chrome:// tab cleanly without attaching.
  await assert.rejects(
    () => engine.dispatchRpc('bot_pa', 'page_action_read', { tab_id: 2 }),
    /禁止访问非 HTTP\/HTTPS/,
  );

  // 4. page_action_fill enforces validation and detaches ephemerally.
  await assert.rejects(
    () => engine.dispatchRpc('bot_pa', 'page_action_fill', { fields: [] }),
    /1–20/,
  );
  const fillRes = await engine.dispatchRpc('bot_pa', 'page_action_fill', {
    tab_id: 1,
    fields: [
      { target: 'email', value: 'a@example.com' },
      { target: 'pwd', value: 'secret' },
    ],
  });
  assert.equal(fillRes.filled_count, 1);
  assert.equal(fillRes.results[1].blocked, true);
  assert.ok(mock.tabs.has(1));

  // 5. page_action_pick focuses tab, returns element info, and detaches.
  const detachBeforePick = mock.detachedTabs.length;
  const pickRes = await engine.dispatchRpc('bot_pa', 'page_action_pick', {
    tab_id: 1,
    prompt: '点选提交按钮',
    timeout_ms: 8000,
  });
  assert.equal(pickRes.picked, true);
  assert.equal(pickRes.element.selector, '#submit-btn');
  assert.ok(mock.detachedTabs.length > detachBeforePick);
  assert.ok(mock.tabs.has(1));
});
