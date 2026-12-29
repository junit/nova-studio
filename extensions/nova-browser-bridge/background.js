import { CdpTaskEngine } from './lib/cdp-engine.js';
import { EXTENSION_VERSION, parsePairingInput } from './lib/protocol.js';
import { BridgeWsClient } from './lib/ws-client.js';

const STORAGE_KEY = 'nova_bridge_config';
const KEEPALIVE_ALARM = 'nova-bridge-keepalive';

function detectBrowserName() {
  const ua = globalThis.navigator?.userAgent || '';
  const edge = ua.match(/Edg\/([\d.]+)/);
  if (edge) return `Edge ${edge[1].split('.')[0]}`;
  const chrome = ua.match(/Chrome\/([\d.]+)/);
  if (chrome) return `Chrome ${chrome[1].split('.')[0]}`;
  return 'Chromium';
}

async function readConfig() {
  const raw = await chrome.storage.local.get(STORAGE_KEY);
  const cfg = raw?.[STORAGE_KEY];
  if (!cfg || !cfg.wsUrl || !cfg.deviceToken) return null;
  return cfg;
}

async function saveConfig(cfg) {
  await chrome.storage.local.set({ [STORAGE_KEY]: cfg });
}

async function clearConfig() {
  await chrome.storage.local.remove(STORAGE_KEY);
}

const engine = new CdpTaskEngine({
  chromeApi: chrome,
  onTaskEvent: (sessionKey, event, extra) => {
    wsClient.sendTaskEvent(sessionKey, event, extra);
    updateBadge();
  },
});

const wsClient = new BridgeWsClient({
  getConfig: readConfig,
  browserName: detectBrowserName(),
  onRpc: (sessionKey, method, params) => engine.dispatchRpc(sessionKey, method, params),
  onTaskControl: (sessionKey, action) => {
    if (action === 'pause') {
      engine.setPaused(sessionKey, true);
    } else if (action === 'resume') {
      engine.setPaused(sessionKey, false);
    } else if (action === 'stop') {
      void engine.stopTask(sessionKey);
    }
    updateBadge();
  },
  onStateChange: () => {
    updateBadge();
  },
  onRevoked: () => {
    void engine.closeAllTasks();
    void clearConfig();
    updateBadge();
  },
});

function updateBadge() {
  const tasks = engine.listTasks();
  const hasPaused = tasks.some((t) => t.paused);
  let text = '';
  let color = '#64748b';
  if (wsClient.state === 'revoked') {
    text = '!';
    color = '#e11d48';
  } else if (hasPaused) {
    text = 'II';
    color = '#d97706';
  } else if (wsClient.state === 'connected') {
    text = tasks.length > 0 ? String(tasks.length) : 'ON';
    color = '#059669';
  } else if (wsClient.state === 'connecting' || wsClient.state === 'reconnecting') {
    text = '...';
    color = '#0284c7';
  }
  void chrome.action.setBadgeText({ text });
  void chrome.action.setBadgeBackgroundColor({ color });
}

function ensureAlarm() {
  chrome.alarms.create(KEEPALIVE_ALARM, { periodInMinutes: 0.5 });
}

chrome.debugger.onEvent.addListener((source, method, params) => {
  engine.handleDebuggerEvent(source, method, params);
});

chrome.debugger.onDetach.addListener((source, reason) => {
  if (typeof source?.tabId === 'number') {
    engine.handleDebuggerDetached(source.tabId, reason);
  }
});

chrome.tabs.onRemoved.addListener((tabId) => {
  engine.handleTabRemoved(tabId);
});

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm?.name === KEEPALIVE_ALARM) {
    void wsClient.ensureConnected();
  }
});

chrome.runtime.onInstalled.addListener(() => {
  ensureAlarm();
  void wsClient.connect({ resetBackoff: true });
});

chrome.runtime.onStartup.addListener(() => {
  ensureAlarm();
  void wsClient.connect({ resetBackoff: true });
});

chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  const action = String(message?.action || '');
  (async () => {
    if (action === 'get_state') {
      const cfg = await readConfig();
      if (cfg && wsClient.state === 'unpaired') {
        void wsClient.connect();
      }
      return {
        ok: true,
        status: wsClient.state,
        paired: Boolean(cfg),
        serverOrigin: cfg?.serverOrigin || '',
        deviceId: cfg?.deviceId || '',
        label: cfg?.label || '',
        extensionVersion: EXTENSION_VERSION,
        lastError: wsClient.lastError || '',
        tasks: engine.listTasks(),
      };
    }

    if (action === 'pair') {
      const parsed = parsePairingInput(message?.input, message?.serverOrigin);
      const browserName = detectBrowserName();
      const resp = await fetch(parsed.exchangeUrl, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          pairing_code: parsed.code,
          label: String(message?.label || '').trim() || browserName,
          extension_version: EXTENSION_VERSION,
          browser_name: browserName,
        }),
      });
      const body = await resp.json().catch(() => ({}));
      if (!resp.ok || !body?.device_token) {
        throw new Error(body?.detail || `配对失败（HTTP ${resp.status}）`);
      }
      const nextCfg = {
        serverOrigin: parsed.serverOrigin,
        wsUrl: parsed.wsUrl,
        deviceId: String(body.device_id || ''),
        deviceToken: String(body.device_token),
        label: String(body.label || browserName),
      };
      await saveConfig(nextCfg);
      ensureAlarm();
      wsClient.disconnect();
      await wsClient.connect({ resetBackoff: true });
      return { ok: true, label: nextCfg.label, serverOrigin: nextCfg.serverOrigin };
    }

    if (action === 'reconnect') {
      ensureAlarm();
      await wsClient.connect({ resetBackoff: true });
      return { ok: true, status: wsClient.state };
    }

    if (action === 'disconnect') {
      await engine.closeAllTasks();
      wsClient.disconnect();
      await clearConfig();
      wsClient._setState('unpaired', '');
      updateBadge();
      return { ok: true };
    }

    if (action === 'pause_task') {
      engine.setPaused(String(message.sessionKey || ''), true);
      return { ok: true };
    }

    if (action === 'resume_task') {
      engine.setPaused(String(message.sessionKey || ''), false);
      return { ok: true };
    }

    if (action === 'focus_task') {
      await engine.focusTask(String(message.sessionKey || ''));
      return { ok: true };
    }

    if (action === 'return_task') {
      await engine.returnBorrowedTab(String(message.sessionKey || ''));
      updateBadge();
      return { ok: true };
    }

    if (action === 'stop_task') {
      await engine.stopTask(String(message.sessionKey || ''));
      updateBadge();
      return { ok: true };
    }

    return { ok: false, error: `未知操作: ${action}` };
  })()
    .then((res) => sendResponse(res))
    .catch((err) => sendResponse({ ok: false, error: err instanceof Error ? err.message : String(err) }));
  return true;
});

ensureAlarm();
void wsClient.connect();
