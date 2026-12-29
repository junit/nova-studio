/**
 * Dedicated-tab Chrome DevTools Protocol (chrome.debugger) engine.
 * Strictly isolates AI actions to tabs created by this engine (V1 security boundary).
 */

import {
  buildFocusAndSetValueExpression,
  buildHighlightExpression,
  buildLocateRefExpression,
  buildScrollExpression,
  buildSnapshotExpression,
} from './dom-scripts.js';
import {
  parseKeySpec,
  sanitizeLogUrl,
  validateExtensionUrl,
} from './protocol.js';

const MAX_LOG_BUFFER = 300;
const REF_RE = /^e\d+$/;

function validateRef(ref) {
  const clean = String(ref || '').trim();
  if (!REF_RE.test(clean)) {
    throw new Error(`非法元素引用 ID: ${clean}，仅允许 e1/e2 等数字索引`);
  }
  return clean;
}

function estimateBase64Bytes(b64) {
  const s = String(b64 || '');
  if (!s) return 0;
  const padding = s.endsWith('==') ? 2 : s.endsWith('=') ? 1 : 0;
  return Math.max(0, Math.floor((s.length * 3) / 4) - padding);
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

export class CdpTaskEngine {
  /**
   * @param {{
   *   chromeApi: typeof chrome,
   *   onTaskEvent?: (sessionKey: string, event: string, extra?: Record<string, any>) => void,
   *   settleMs?: number,
   * }} options
   */
  constructor({ chromeApi, onTaskEvent = null, settleMs = 450 }) {
    this.chrome = chromeApi;
    this.onTaskEvent = onTaskEvent;
    this.settleMs = Math.max(0, Number(settleMs) || 0);
    /** @type {Map<string, any>} */
    this.tasks = new Map();
    /** @type {Map<number, string>} */
    this.tabToSession = new Map();
  }

  _emit(sessionKey, event, extra = {}) {
    if (typeof this.onTaskEvent === 'function') {
      try {
        this.onTaskEvent(sessionKey, event, extra);
      } catch {
        // Ignore observer failures.
      }
    }
  }

  _pushBounded(arr, item) {
    arr.push(item);
    if (arr.length > MAX_LOG_BUFFER) {
      arr.splice(0, arr.length - MAX_LOG_BUFFER);
    }
  }

  async _sendCommand(tabId, method, params = {}) {
    return await this.chrome.debugger.sendCommand({ tabId }, method, params);
  }

  async _evaluate(tabId, expression) {
    const res = await this._sendCommand(tabId, 'Runtime.evaluate', {
      expression,
      returnByValue: true,
      awaitPromise: true,
    });
    if (res?.exceptionDetails) {
      const text =
        res.exceptionDetails.exception?.description ||
        res.exceptionDetails.text ||
        '页面脚本执行异常';
      throw new Error(String(text).slice(0, 300));
    }
    return res?.result?.value;
  }

  async _attachTaskDebugger(task) {
    if (task.attached) return;
    await this.chrome.debugger.attach({ tabId: task.tabId }, '1.3');
    task.attached = true;
    await this._sendCommand(task.tabId, 'Page.enable');
    await this._sendCommand(task.tabId, 'Runtime.enable');
    await this._sendCommand(task.tabId, 'Network.enable');
    await this._sendCommand(task.tabId, 'Log.enable');
  }

  async _ensureTaskTab(sessionKey, initialUrl) {
    const existing = this.tasks.get(sessionKey);
    if (existing) {
      try {
        const tab = await this.chrome.tabs.get(existing.tabId);
        if (tab && typeof tab.id === 'number') {
          existing.windowId = tab.windowId ?? existing.windowId;
          await this._attachTaskDebugger(existing);
          return { task: existing, created: false };
        }
      } catch {
        this._cleanupTaskLocal(existing.sessionKey);
      }
    }
    const tab = await this.chrome.tabs.create({ url: initialUrl, active: false });
    const task = {
      sessionKey,
      tabId: tab.id,
      windowId: tab.windowId ?? null,
      attached: false,
      paused: false,
      url: initialUrl,
      title: tab.title || '',
      refs: new Map(),
      consoleLogs: [],
      networkLogs: [],
      pendingRequests: new Map(),
      updatedAt: Date.now(),
    };
    this.tasks.set(sessionKey, task);
    this.tabToSession.set(tab.id, sessionKey);
    try {
      await this._attachTaskDebugger(task);
    } catch (err) {
      this._cleanupTaskLocal(sessionKey);
      try {
        await this.chrome.tabs.remove(tab.id);
      } catch {
        // ignore cleanup failure
      }
      throw err;
    }
    return { task, created: true };
  }

  _requireTask(sessionKey) {
    const task = this.tasks.get(sessionKey);
    if (!task) {
      throw new Error('当前还没有打开的 AI 任务标签页，请先调用 browser_open');
    }
    return task;
  }

  async _syncTaskMeta(task) {
    try {
      const info = await this._evaluate(
        task.tabId,
        '({ url: String(location.href || ""), title: String(document.title || "") })',
      );
      if (info && typeof info === 'object') {
        if (info.url) task.url = String(info.url);
        if (info.title !== undefined) task.title = String(info.title || '');
      }
    } catch {
      try {
        const tab = await this.chrome.tabs.get(task.tabId);
        if (tab?.url) task.url = String(tab.url);
        if (tab?.title) task.title = String(tab.title);
      } catch {
        // ignore
      }
    }
    task.updatedAt = Date.now();
  }

  async _waitForLoad(tabId, timeoutMs = 10000) {
    const deadline = Date.now() + Math.max(500, timeoutMs);
    while (Date.now() < deadline) {
      try {
        const tab = await this.chrome.tabs.get(tabId);
        if (tab?.status === 'complete') return;
      } catch {
        return;
      }
      await sleep(120);
    }
  }

  async _dispatchKey(tabId, spec) {
    const base = {
      key: spec.key,
      code: spec.code,
      windowsVirtualKeyCode: spec.windowsVirtualKeyCode,
      nativeVirtualKeyCode: spec.windowsVirtualKeyCode,
      modifiers: spec.modifiers || 0,
    };
    await this._sendCommand(tabId, 'Input.dispatchKeyEvent', {
      type: spec.text ? 'keyDown' : 'rawKeyDown',
      ...base,
      ...(spec.text ? { text: spec.text, unmodifiedText: spec.text } : {}),
    });
    await this._sendCommand(tabId, 'Input.dispatchKeyEvent', {
      type: 'keyUp',
      ...base,
    });
  }

  _cleanupTaskLocal(sessionKey) {
    const task = this.tasks.get(sessionKey);
    if (!task) return null;
    this.tasks.delete(sessionKey);
    this.tabToSession.delete(task.tabId);
    task.attached = false;
    task.refs.clear();
    task.pendingRequests.clear();
    return task;
  }

  handleDebuggerEvent(source, method, params = {}) {
    const tabId = source?.tabId;
    if (typeof tabId !== 'number') return;
    const sessionKey = this.tabToSession.get(tabId);
    if (!sessionKey) return;
    const task = this.tasks.get(sessionKey);
    if (!task) return;

    if (method === 'Runtime.consoleAPICalled') {
      const levelRaw = String(params.type || 'log').toLowerCase();
      const level = levelRaw === 'warn' ? 'warning' : levelRaw;
      const text = (params.args || [])
        .map((a) => {
          if (a?.value !== undefined) return String(a.value);
          if (a?.description) return String(a.description);
          return String(a?.type || '');
        })
        .join(' ')
        .slice(0, 1000);
      this._pushBounded(task.consoleLogs, {
        level,
        text,
        ts: Date.now(),
      });
      return;
    }

    if (method === 'Runtime.exceptionThrown') {
      const details = params.exceptionDetails || {};
      const text = String(
        details.exception?.description || details.text || 'Uncaught exception',
      ).slice(0, 1000);
      this._pushBounded(task.consoleLogs, {
        level: 'pageerror',
        text,
        ts: Date.now(),
      });
      return;
    }

    if (method === 'Log.entryAdded') {
      const entry = params.entry || {};
      const levelRaw = String(entry.level || 'log').toLowerCase();
      this._pushBounded(task.consoleLogs, {
        level: levelRaw === 'verbose' ? 'debug' : levelRaw,
        text: String(entry.text || '').slice(0, 1000),
        ts: Date.now(),
      });
      return;
    }

    if (method === 'Network.requestWillBeSent') {
      const reqId = String(params.requestId || '');
      if (!reqId) return;
      task.pendingRequests.set(reqId, {
        method: String(params.request?.method || 'GET'),
        url: sanitizeLogUrl(params.request?.url || ''),
        resource_type: String(params.type || 'other').toLowerCase(),
        started_at: Date.now(),
      });
      if (task.pendingRequests.size > MAX_LOG_BUFFER) {
        const firstKey = task.pendingRequests.keys().next().value;
        task.pendingRequests.delete(firstKey);
      }
      return;
    }

    if (method === 'Network.responseReceived') {
      const reqId = String(params.requestId || '');
      const pending = task.pendingRequests.get(reqId);
      task.pendingRequests.delete(reqId);
      const status = Number(params.response?.status || 0);
      this._pushBounded(task.networkLogs, {
        method: pending?.method || 'GET',
        url: sanitizeLogUrl(params.response?.url || pending?.url || ''),
        status,
        ok: status >= 200 && status < 400,
        failed: status >= 400,
        resource_type: String(params.type || pending?.resource_type || 'other').toLowerCase(),
        ts: Date.now(),
      });
      return;
    }

    if (method === 'Network.loadingFailed') {
      const reqId = String(params.requestId || '');
      const pending = task.pendingRequests.get(reqId);
      task.pendingRequests.delete(reqId);
      this._pushBounded(task.networkLogs, {
        method: pending?.method || 'GET',
        url: pending?.url || '',
        status: 0,
        ok: false,
        failed: true,
        error_text: String(params.errorText || 'ERR_FAILED').slice(0, 200),
        resource_type: String(params.type || pending?.resource_type || 'other').toLowerCase(),
        ts: Date.now(),
      });
      return;
    }

    if (method === 'Page.frameNavigated' && !params.frame?.parentId) {
      const nextUrl = String(params.frame?.url || '');
      if (nextUrl) {
        task.url = nextUrl;
        task.updatedAt = Date.now();
        this._emit(sessionKey, 'page_updated', { url: task.url, title: task.title });
      }
    }
  }

  handleDebuggerDetached(tabId, reason = '') {
    const sessionKey = this.tabToSession.get(tabId);
    if (!sessionKey) return;
    const task = this.tasks.get(sessionKey);
    if (!task) return;
    task.attached = false;
    task.updatedAt = Date.now();
    this._emit(sessionKey, 'error', { error: `浏览器调试已断开 (${reason || 'detached'})` });
  }

  handleTabRemoved(tabId) {
    const sessionKey = this.tabToSession.get(tabId);
    if (!sessionKey) return;
    this._cleanupTaskLocal(sessionKey);
    this._emit(sessionKey, 'tab_closed', {});
  }

  async dispatchRpc(sessionKey, method, params = {}) {
    const key = String(sessionKey || '').trim() || 'default';
    switch (method) {
      case 'open': {
        const safeUrl = validateExtensionUrl(params.url);
        const { task, created } = await this._ensureTaskTab(key, safeUrl);
        if (!created) {
          task.refs.clear();
          await this._sendCommand(task.tabId, 'Page.navigate', { url: safeUrl });
        }
        await this._waitForLoad(task.tabId, 10000);
        if (this.settleMs > 0) await sleep(this.settleMs);
        await this._syncTaskMeta(task);
        this._emit(key, 'page_updated', { url: task.url, title: task.title });
        return { url: task.url, title: task.title, status: 200 };
      }

      case 'snapshot': {
        const task = this._requireTask(key);
        await this._attachTaskDebugger(task);
        const data = await this._evaluate(task.tabId, buildSnapshotExpression(params.max_chars));
        if (!data || typeof data !== 'object') {
          throw new Error('无法读取页面快照');
        }
        task.refs.clear();
        for (const item of data.refs || []) {
          if (item?.ref) task.refs.set(item.ref, item);
        }
        task.url = String(data.url || task.url);
        task.title = String(data.title || task.title);
        task.updatedAt = Date.now();
        this._emit(key, 'page_updated', { url: task.url, title: task.title });
        return data;
      }

      case 'inspect_element': {
        const cleanRef = validateRef(params.ref);
        const task = this._requireTask(key);
        await this._attachTaskDebugger(task);
        const cached = task.refs.get(cleanRef);
        if (cached) {
          return { url: task.url, title: task.title, ...cached };
        }
        const located = await this._evaluate(task.tabId, buildLocateRefExpression(cleanRef));
        if (!located) {
          throw new Error(`未找到元素引用 '${cleanRef}'，请先调用 browser_snapshot 获取最新索引`);
        }
        return {
          url: located.url || task.url,
          title: located.title || task.title,
          ref: located.ref,
          tag: located.tag,
          role: located.role,
          text: located.text,
          href: located.href,
        };
      }

      case 'screenshot': {
        const task = this._requireTask(key);
        await this._attachTaskDebugger(task);
        const highlightRef = params.highlight_ref ? validateRef(params.highlight_ref) : null;
        let highlighted = false;
        if (highlightRef) {
          try {
            highlighted = Boolean(
              await this._evaluate(task.tabId, buildHighlightExpression(highlightRef, true)),
            );
          } catch {
            highlighted = false;
          }
        }
        const format = String(params.format || 'png').toLowerCase() === 'jpeg' ? 'jpeg' : 'png';
        const shotParams = { format };
        if (format === 'jpeg') {
          shotParams.quality = Math.max(20, Math.min(95, Math.round(Number(params.quality) || 65)));
        }
        if (params.full_page) {
          shotParams.captureBeyondViewport = true;
        }
        let result;
        try {
          result = await this._sendCommand(task.tabId, 'Page.captureScreenshot', shotParams);
        } finally {
          if (highlighted && highlightRef) {
            try {
              await this._evaluate(task.tabId, buildHighlightExpression(highlightRef, false));
            } catch {
              // ignore restore errors
            }
          }
        }
        const b64 = String(result?.data || '');
        await this._syncTaskMeta(task);
        return {
          url: task.url,
          title: task.title,
          content_b64: b64,
          format,
          size: estimateBase64Bytes(b64),
        };
      }

      case 'click': {
        const cleanRef = validateRef(params.ref);
        const task = this._requireTask(key);
        await this._attachTaskDebugger(task);
        const located = await this._evaluate(task.tabId, buildLocateRefExpression(cleanRef));
        if (!located) {
          throw new Error(`未找到元素引用 '${cleanRef}'，请先刷新 browser_snapshot`);
        }
        const { x, y } = located;
        await this._sendCommand(task.tabId, 'Input.dispatchMouseEvent', {
          type: 'mouseMoved',
          x,
          y,
          button: 'none',
        });
        await this._sendCommand(task.tabId, 'Input.dispatchMouseEvent', {
          type: 'mousePressed',
          x,
          y,
          button: 'left',
          clickCount: 1,
        });
        await this._sendCommand(task.tabId, 'Input.dispatchMouseEvent', {
          type: 'mouseReleased',
          x,
          y,
          button: 'left',
          clickCount: 1,
        });
        if (this.settleMs > 0) await sleep(this.settleMs);
        await this._waitForLoad(task.tabId, 5000);
        await this._syncTaskMeta(task);
        this._emit(key, 'page_updated', { url: task.url, title: task.title });
        return { url: task.url, title: task.title, clicked: cleanRef };
      }

      case 'type': {
        const cleanRef = validateRef(params.ref);
        const task = this._requireTask(key);
        await this._attachTaskDebugger(task);
        const res = await this._evaluate(
          task.tabId,
          buildFocusAndSetValueExpression(cleanRef, params.text ?? ''),
        );
        if (!res || !res.ok) {
          throw new Error(res?.error || `向元素 '${cleanRef}' 输入文本失败`);
        }
        const submitted = Boolean(params.submit);
        if (submitted) {
          await this._dispatchKey(task.tabId, parseKeySpec('Enter'));
          if (this.settleMs > 0) await sleep(this.settleMs);
          await this._waitForLoad(task.tabId, 5000);
        }
        await this._syncTaskMeta(task);
        return { url: task.url, title: task.title, typed: cleanRef, submitted };
      }

      case 'press': {
        const task = this._requireTask(key);
        await this._attachTaskDebugger(task);
        const cleanRef = params.ref ? validateRef(params.ref) : '';
        if (cleanRef) {
          const located = await this._evaluate(task.tabId, buildLocateRefExpression(cleanRef));
          if (!located) {
            throw new Error(`未找到元素引用 '${cleanRef}'，请先刷新 browser_snapshot`);
          }
          await this._sendCommand(task.tabId, 'Input.dispatchMouseEvent', {
            type: 'mousePressed',
            x: located.x,
            y: located.y,
            button: 'left',
            clickCount: 1,
          });
          await this._sendCommand(task.tabId, 'Input.dispatchMouseEvent', {
            type: 'mouseReleased',
            x: located.x,
            y: located.y,
            button: 'left',
            clickCount: 1,
          });
        }
        const spec = parseKeySpec(params.key);
        await this._dispatchKey(task.tabId, spec);
        if (spec.key === 'Enter') {
          if (this.settleMs > 0) await sleep(this.settleMs);
          await this._waitForLoad(task.tabId, 5000);
        }
        await this._syncTaskMeta(task);
        return { url: task.url, title: task.title, pressed: String(params.key), ref: cleanRef };
      }

      case 'scroll': {
        const task = this._requireTask(key);
        await this._attachTaskDebugger(task);
        const cleanRef = params.ref ? validateRef(params.ref) : null;
        const info = await this._evaluate(
          task.tabId,
          buildScrollExpression(params.direction, params.amount, cleanRef),
        );
        if (info === null && cleanRef) {
          throw new Error(`未找到元素引用 '${cleanRef}'，请先刷新 browser_snapshot`);
        }
        await this._syncTaskMeta(task);
        return {
          url: task.url,
          title: task.title,
          direction: String(params.direction || 'down').toLowerCase(),
          amount: Math.max(50, Math.min(5000, Math.round(Number(params.amount) || 600))),
          ...(info && typeof info === 'object' ? info : {}),
        };
      }

      case 'console_logs': {
        const task = this._requireTask(key);
        const levelNorm = String(params.level || 'all').trim().toLowerCase();
        const clamped = Math.max(1, Math.min(200, Math.round(Number(params.limit) || 50)));
        const items = [...task.consoleLogs];
        const errorCount = items.filter((i) => i.level === 'error' || i.level === 'pageerror').length;
        let filtered = items;
        if (levelNorm === 'error') {
          filtered = items.filter((i) => i.level === 'error' || i.level === 'pageerror');
        } else if (levelNorm === 'warning') {
          filtered = items.filter(
            (i) => i.level === 'warning' || i.level === 'warn' || i.level === 'error' || i.level === 'pageerror',
          );
        } else if (levelNorm === 'log') {
          filtered = items.filter((i) => i.level === 'log' || i.level === 'info' || i.level === 'debug');
        }
        const selected = filtered.slice(-clamped);
        const totalBuffered = items.length;
        if (params.clear) task.consoleLogs = [];
        return {
          url: sanitizeLogUrl(task.url),
          title: task.title,
          level: levelNorm || 'all',
          total_buffered: totalBuffered,
          error_count: errorCount,
          returned: selected.length,
          entries: selected,
        };
      }

      case 'network_logs': {
        const task = this._requireTask(key);
        const statusNorm = String(params.status || 'all').trim().toLowerCase();
        const urlSub = String(params.url_contains || '').trim().toLowerCase();
        const rtypeNorm = String(params.resource_type || '').trim().toLowerCase();
        const clamped = Math.max(1, Math.min(200, Math.round(Number(params.limit) || 50)));
        const items = [...task.networkLogs];
        const failedCount = items.filter((i) => Boolean(i.failed)).length;
        const filtered = items.filter((i) => {
          if (statusNorm === 'failed' && !i.failed) return false;
          if (statusNorm === '4xx_5xx' && Number(i.status || 0) < 400) return false;
          if (statusNorm === 'ok' && !i.ok) return false;
          if (urlSub && !String(i.url || '').toLowerCase().includes(urlSub)) return false;
          if (rtypeNorm && rtypeNorm !== String(i.resource_type || '').toLowerCase()) return false;
          return true;
        });
        const selected = filtered.slice(-clamped);
        const totalBuffered = items.length;
        if (params.clear) task.networkLogs = [];
        return {
          url: sanitizeLogUrl(task.url),
          title: task.title,
          status_filter: statusNorm || 'all',
          total_buffered: totalBuffered,
          failed_count: failedCount,
          returned: selected.length,
          entries: selected,
        };
      }

      case 'focus':
        return await this.focusTask(key);

      case 'close_task':
        return await this.stopTask(key);

      default:
        throw new Error(`本机浏览器扩展不支持的命令: ${method}`);
    }
  }

  setPaused(sessionKey, paused) {
    const task = this.tasks.get(sessionKey);
    if (!task) return false;
    task.paused = Boolean(paused);
    task.updatedAt = Date.now();
    this._emit(sessionKey, task.paused ? 'paused' : 'resumed', {});
    return true;
  }

  async focusTask(sessionKey) {
    const task = this._requireTask(sessionKey);
    if (this.chrome.windows?.update && task.windowId !== null && task.windowId !== undefined) {
      await this.chrome.windows.update(task.windowId, { focused: true });
    }
    await this.chrome.tabs.update(task.tabId, { active: true });
    await this._syncTaskMeta(task);
    return { focused: true, tab_id: task.tabId, url: task.url, title: task.title };
  }

  async stopTask(sessionKey) {
    const task = this._cleanupTaskLocal(sessionKey);
    if (!task) return { closed: true };
    try {
      await this.chrome.debugger.detach({ tabId: task.tabId });
    } catch {
      // ignore already detached
    }
    try {
      await this.chrome.tabs.remove(task.tabId);
    } catch {
      // ignore already closed
    }
    this._emit(sessionKey, 'stopped', {});
    return { closed: true };
  }

  async closeAllTasks() {
    const keys = [...this.tasks.keys()];
    for (const key of keys) {
      await this.stopTask(key);
    }
  }

  listTasks() {
    return [...this.tasks.values()].map((task) => ({
      session_key: task.sessionKey,
      tab_id: task.tabId,
      url: task.url,
      title: task.title,
      paused: Boolean(task.paused),
      attached: Boolean(task.attached),
      updated_at: task.updatedAt,
    }));
  }
}
