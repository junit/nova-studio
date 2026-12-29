/**
 * Multi-tab Chrome DevTools Protocol (chrome.debugger) engine.
 * Isolates AI actions to owned task tabs plus explicitly approved borrowed user tabs.
 * Ironclad invariant: NEVER call chrome.tabs.remove() on a borrowed user tab under any path.
 */

import {
  buildElementPickerExpression,
  buildFocusAndSetValueExpression,
  buildHighlightExpression,
  buildLocateRefExpression,
  buildPageFillExpression,
  buildScrollExpression,
  buildSelectOptionExpression,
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

function isBorrowableUrl(rawUrl) {
  try {
    validateExtensionUrl(rawUrl);
    return true;
  } catch {
    return false;
  }
}

function createTabEntry({ tabId, windowId = null, owned = true, borrowed = false, url = '', title = '' }) {
  return {
    tabId,
    windowId,
    owned: Boolean(owned) && !borrowed,
    borrowed: Boolean(borrowed),
    attached: false,
    url: String(url || ''),
    title: String(title || ''),
    refs: new Map(),
    consoleLogs: [],
    networkLogs: [],
    pendingRequests: new Map(),
  };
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

  _getActiveEntry(task) {
    if (!task) return null;
    if (task.activeTabId !== null && task.tabs.has(task.activeTabId)) {
      return task.tabs.get(task.activeTabId);
    }
    const entries = [...task.tabs.values()];
    if (entries.length === 0) return null;
    const fallback = entries[entries.length - 1];
    task.activeTabId = fallback.tabId;
    return fallback;
  }

  _findBorrowedEntry(task, preferredTabId = null) {
    if (!task) return null;
    if (preferredTabId !== null && task.tabs.has(preferredTabId)) {
      const candidate = task.tabs.get(preferredTabId);
      if (candidate?.borrowed) return candidate;
    }
    const active = this._getActiveEntry(task);
    if (active?.borrowed) return active;
    for (const entry of task.tabs.values()) {
      if (entry.borrowed) return entry;
    }
    return null;
  }

  _getOrCreateTask(sessionKey) {
    let task = this.tasks.get(sessionKey);
    if (!task) {
      task = {
        sessionKey,
        activeTabId: null,
        tabs: new Map(),
        paused: false,
        updatedAt: Date.now(),
      };
      this.tasks.set(sessionKey, task);
    }
    return task;
  }

  async _attachEntryDebugger(entry) {
    if (entry.attached) return;
    await this.chrome.debugger.attach({ tabId: entry.tabId }, '1.3');
    entry.attached = true;
    await this._sendCommand(entry.tabId, 'Page.enable');
    await this._sendCommand(entry.tabId, 'Runtime.enable');
    await this._sendCommand(entry.tabId, 'Network.enable');
    await this._sendCommand(entry.tabId, 'Log.enable');
  }

  async _detachQuietly(tabId) {
    try {
      await this.chrome.debugger.detach({ tabId });
    } catch {
      // ignore already detached
    }
  }

  async _createOwnedTab(sessionKey, initialUrl) {
    const targetUrl = initialUrl || 'about:blank';
    const tab = await this.chrome.tabs.create({ url: targetUrl, active: false });
    const task = this._getOrCreateTask(sessionKey);
    const entry = createTabEntry({
      tabId: tab.id,
      windowId: tab.windowId ?? null,
      owned: true,
      borrowed: false,
      url: targetUrl,
      title: tab.title || '',
    });
    task.tabs.set(tab.id, entry);
    task.activeTabId = tab.id;
    task.updatedAt = Date.now();
    this.tabToSession.set(tab.id, sessionKey);
    try {
      await this._attachEntryDebugger(entry);
    } catch (err) {
      this._removeTabEntryLocal(sessionKey, tab.id);
      try {
        await this.chrome.tabs.remove(tab.id);
      } catch {
        // ignore cleanup failure
      }
      throw err;
    }
    return { task, entry };
  }

  async _ensureTaskTab(sessionKey, initialUrl) {
    const existing = this.tasks.get(sessionKey);
    const active = this._getActiveEntry(existing);
    if (existing && active) {
      try {
        const tab = await this.chrome.tabs.get(active.tabId);
        if (tab && typeof tab.id === 'number') {
          active.windowId = tab.windowId ?? active.windowId;
          await this._attachEntryDebugger(active);
          return { task: existing, entry: active, created: false };
        }
      } catch {
        this._removeTabEntryLocal(sessionKey, active.tabId);
      }
    }
    const { task, entry } = await this._createOwnedTab(sessionKey, initialUrl);
    return { task, entry, created: true };
  }

  _requireActive(sessionKey) {
    const task = this.tasks.get(sessionKey);
    const entry = this._getActiveEntry(task);
    if (!task || !entry) {
      throw new Error('当前还没有打开的 AI 任务标签页，请先调用 browser_open 或借用标签页');
    }
    return { task, entry };
  }

  async _syncEntryMeta(task, entry) {
    try {
      const info = await this._evaluate(
        entry.tabId,
        '({ url: String(location.href || ""), title: String(document.title || "") })',
      );
      if (info && typeof info === 'object') {
        if (info.url) entry.url = String(info.url);
        if (info.title !== undefined) entry.title = String(info.title || '');
      }
    } catch {
      try {
        const tab = await this.chrome.tabs.get(entry.tabId);
        if (tab?.url) entry.url = String(tab.url);
        if (tab?.title) entry.title = String(tab.title);
      } catch {
        // ignore
      }
    }
    if (task) task.updatedAt = Date.now();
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

  _removeTabEntryLocal(sessionKey, tabId) {
    const task = this.tasks.get(sessionKey);
    if (!task) return { task: null, entry: null, hasActiveTab: false, hasBorrowedTab: false };
    const entry = task.tabs.get(tabId) || null;
    task.tabs.delete(tabId);
    if (this.tabToSession.get(tabId) === sessionKey) {
      this.tabToSession.delete(tabId);
    }
    if (entry) {
      entry.attached = false;
      entry.refs.clear();
      entry.pendingRequests.clear();
    }
    const remaining = [...task.tabs.values()];
    if (remaining.length === 0) {
      this.tasks.delete(sessionKey);
      return { task, entry, hasActiveTab: false, hasBorrowedTab: false };
    }
    if (task.activeTabId === tabId) {
      task.activeTabId = remaining[remaining.length - 1].tabId;
    }
    task.updatedAt = Date.now();
    return {
      task,
      entry,
      hasActiveTab: true,
      hasBorrowedTab: remaining.some((item) => item.borrowed),
    };
  }

  _cleanupTaskLocal(sessionKey) {
    const task = this.tasks.get(sessionKey);
    if (!task) return [];
    this.tasks.delete(sessionKey);
    const entries = [...task.tabs.values()];
    task.tabs.clear();
    for (const entry of entries) {
      if (this.tabToSession.get(entry.tabId) === sessionKey) {
        this.tabToSession.delete(entry.tabId);
      }
      entry.attached = false;
      entry.refs.clear();
      entry.pendingRequests.clear();
    }
    return entries;
  }

  _findEntryByTabId(tabId) {
    const sessionKey = this.tabToSession.get(tabId);
    if (!sessionKey) return null;
    const task = this.tasks.get(sessionKey);
    const entry = task?.tabs.get(tabId);
    if (!task || !entry) return null;
    return { sessionKey, task, entry };
  }

  handleDebuggerEvent(source, method, params = {}) {
    const tabId = source?.tabId;
    if (typeof tabId !== 'number') return;
    const found = this._findEntryByTabId(tabId);
    if (!found) return;
    const { sessionKey, task, entry } = found;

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
      this._pushBounded(entry.consoleLogs, {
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
      this._pushBounded(entry.consoleLogs, {
        level: 'pageerror',
        text,
        ts: Date.now(),
      });
      return;
    }

    if (method === 'Log.entryAdded') {
      const logEntry = params.entry || {};
      const levelRaw = String(logEntry.level || 'log').toLowerCase();
      this._pushBounded(entry.consoleLogs, {
        level: levelRaw === 'verbose' ? 'debug' : levelRaw,
        text: String(logEntry.text || '').slice(0, 1000),
        ts: Date.now(),
      });
      return;
    }

    if (method === 'Network.requestWillBeSent') {
      const reqId = String(params.requestId || '');
      if (!reqId) return;
      entry.pendingRequests.set(reqId, {
        method: String(params.request?.method || 'GET'),
        url: sanitizeLogUrl(params.request?.url || ''),
        resource_type: String(params.type || 'other').toLowerCase(),
        started_at: Date.now(),
      });
      if (entry.pendingRequests.size > MAX_LOG_BUFFER) {
        const firstKey = entry.pendingRequests.keys().next().value;
        entry.pendingRequests.delete(firstKey);
      }
      return;
    }

    if (method === 'Network.responseReceived') {
      const reqId = String(params.requestId || '');
      const pending = entry.pendingRequests.get(reqId);
      entry.pendingRequests.delete(reqId);
      const status = Number(params.response?.status || 0);
      this._pushBounded(entry.networkLogs, {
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
      const pending = entry.pendingRequests.get(reqId);
      entry.pendingRequests.delete(reqId);
      this._pushBounded(entry.networkLogs, {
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
        entry.url = nextUrl;
        task.updatedAt = Date.now();
        if (task.activeTabId === entry.tabId) {
          this._emit(sessionKey, 'page_updated', { url: entry.url, title: entry.title });
        }
      }
    }
  }

  handleDebuggerDetached(tabId, reason = '') {
    const found = this._findEntryByTabId(tabId);
    if (!found) return;
    const { sessionKey, task, entry } = found;
    entry.attached = false;
    task.updatedAt = Date.now();
    this._emit(sessionKey, 'error', { error: `浏览器调试已断开 (${reason || 'detached'})` });
  }

  handleTabRemoved(tabId) {
    const sessionKey = this.tabToSession.get(tabId);
    if (!sessionKey) return;
    const { hasActiveTab, hasBorrowedTab } = this._removeTabEntryLocal(sessionKey, tabId);
    this._emit(sessionKey, 'tab_closed', {
      tab_id: tabId,
      has_active_tab: hasActiveTab,
      has_borrowed_tab: hasBorrowedTab,
    });
  }

  async _listTabs(sessionKey, scope = 'all') {
    const task = this.tasks.get(sessionKey);
    const activeTabId = task ? this._getActiveEntry(task)?.tabId ?? null : null;
    if (scope === 'task' || !this.chrome.tabs?.query) {
      const tabs = task
        ? [...task.tabs.values()].map((e) => ({
            tab_id: e.tabId,
            window_id: e.windowId,
            url: e.url,
            title: e.title,
            active: e.tabId === activeTabId,
            owned: e.owned,
            borrowed: e.borrowed,
            borrowable: false,
          }))
        : [];
      return { tabs, active_tab_id: activeTabId, scope: task ? 'task' : scope };
    }
    const queried = await this.chrome.tabs.query({});
    const tabs = [];
    for (const t of queried || []) {
      if (typeof t?.id !== 'number') continue;
      const ownerKey = this.tabToSession.get(t.id);
      if (ownerKey && ownerKey !== sessionKey) continue;
      const entry = task?.tabs.get(t.id) || null;
      const inTask = Boolean(entry);
      tabs.push({
        tab_id: t.id,
        window_id: t.windowId ?? null,
        url: String(t.url || entry?.url || ''),
        title: String(t.title || entry?.title || ''),
        active: inTask ? t.id === activeTabId : false,
        browser_active: Boolean(t.active),
        owned: Boolean(entry?.owned),
        borrowed: Boolean(entry?.borrowed),
        borrowable: !inTask && isBorrowableUrl(t.url || ''),
      });
    }
    return { tabs, active_tab_id: activeTabId, scope: 'all' };
  }

  async _borrowTab(sessionKey, rawTabId) {
    const tabId = Number(rawTabId);
    if (!Number.isInteger(tabId) || tabId < 0) {
      throw new Error(`无效的标签页 ID: ${rawTabId}`);
    }
    const ownerKey = this.tabToSession.get(tabId);
    if (ownerKey && ownerKey !== sessionKey) {
      throw new Error(`标签页 #${tabId} 正在被另一个 AI 任务使用，无法借用`);
    }
    const tab = await this.chrome.tabs.get(tabId);
    if (!tab || typeof tab.id !== 'number') {
      throw new Error(`未找到标签页 #${tabId}`);
    }
    const safeUrl = validateExtensionUrl(tab.url || '');
    const task = this._getOrCreateTask(sessionKey);
    const existing = task.tabs.get(tabId);
    if (existing) {
      task.activeTabId = tabId;
      await this._attachEntryDebugger(existing);
      await this._syncEntryMeta(task, existing);
      if (existing.borrowed) {
        this._emit(sessionKey, 'tab_borrowed', {
          tab_id: tabId,
          url: existing.url,
          title: existing.title,
        });
      }
      return {
        tab_id: tabId,
        url: existing.url,
        title: existing.title,
        borrowed: existing.borrowed,
        owned: existing.owned,
      };
    }

    const entry = createTabEntry({
      tabId,
      windowId: tab.windowId ?? null,
      owned: false,
      borrowed: true,
      url: safeUrl,
      title: tab.title || '',
    });
    task.tabs.set(tabId, entry);
    task.activeTabId = tabId;
    task.updatedAt = Date.now();
    this.tabToSession.set(tabId, sessionKey);
    try {
      await this._attachEntryDebugger(entry);
    } catch (err) {
      // Never remove a borrowed user tab on attach error.
      this._removeTabEntryLocal(sessionKey, tabId);
      throw err;
    }
    await this._syncEntryMeta(task, entry);
    this._emit(sessionKey, 'tab_borrowed', {
      tab_id: tabId,
      url: entry.url,
      title: entry.title,
    });
    return {
      tab_id: tabId,
      url: entry.url,
      title: entry.title,
      borrowed: true,
      owned: false,
    };
  }

  async returnBorrowedTab(sessionKey, preferredTabId = null) {
    const task = this.tasks.get(sessionKey);
    if (!task) {
      return { returned: false, returned_count: 0, has_active_tab: false };
    }
    const targets = [];
    if (preferredTabId !== null && preferredTabId !== undefined) {
      const target = this._findBorrowedEntry(task, Number(preferredTabId));
      if (target) targets.push(target);
    } else {
      for (const entry of task.tabs.values()) {
        if (entry.borrowed) targets.push(entry);
      }
    }
    if (targets.length === 0) {
      return {
        returned: false,
        returned_count: 0,
        has_active_tab: task.tabs.size > 0,
      };
    }
    let lastHasActive = false;
    let lastTabId = null;
    for (const entry of targets) {
      lastTabId = entry.tabId;
      // Ironclad rule: detach debugger ONLY — NEVER call chrome.tabs.remove() on a borrowed tab.
      await this._detachQuietly(entry.tabId);
      const removed = this._removeTabEntryLocal(sessionKey, entry.tabId);
      lastHasActive = removed.hasActiveTab;
    }
    this._emit(sessionKey, 'tab_returned', {
      tab_id: lastTabId,
      returned_count: targets.length,
      has_active_tab: lastHasActive,
    });
    return {
      returned: true,
      tab_id: lastTabId,
      returned_count: targets.length,
      has_active_tab: lastHasActive,
    };
  }

  async dispatchRpc(sessionKey, method, params = {}) {
    const key = String(sessionKey || '').trim() || 'default';
    switch (method) {
      case 'open': {
        const safeUrl = validateExtensionUrl(params.url);
        const { task, entry, created } = await this._ensureTaskTab(key, safeUrl);
        if (!created) {
          entry.refs.clear();
          await this._sendCommand(entry.tabId, 'Page.navigate', { url: safeUrl });
        }
        await this._waitForLoad(entry.tabId, 10000);
        if (this.settleMs > 0) await sleep(this.settleMs);
        await this._syncEntryMeta(task, entry);
        this._emit(key, 'page_updated', { url: entry.url, title: entry.title });
        return { url: entry.url, title: entry.title, status: 200 };
      }

      case 'snapshot': {
        const { task, entry } = this._requireActive(key);
        await this._attachEntryDebugger(entry);
        const data = await this._evaluate(entry.tabId, buildSnapshotExpression(params.max_chars));
        if (!data || typeof data !== 'object') {
          throw new Error('无法读取页面快照');
        }
        entry.refs.clear();
        for (const item of data.refs || []) {
          if (item?.ref) entry.refs.set(item.ref, item);
        }
        entry.url = String(data.url || entry.url);
        entry.title = String(data.title || entry.title);
        task.updatedAt = Date.now();
        this._emit(key, 'page_updated', { url: entry.url, title: entry.title });
        return data;
      }

      case 'inspect_element': {
        const cleanRef = validateRef(params.ref);
        const { entry } = this._requireActive(key);
        await this._attachEntryDebugger(entry);
        const cached = entry.refs.get(cleanRef);
        if (cached) {
          return { url: entry.url, title: entry.title, ...cached };
        }
        const located = await this._evaluate(entry.tabId, buildLocateRefExpression(cleanRef));
        if (!located) {
          throw new Error(`未找到元素引用 '${cleanRef}'，请先调用 browser_snapshot 获取最新索引`);
        }
        return {
          url: located.url || entry.url,
          title: located.title || entry.title,
          ref: located.ref,
          tag: located.tag,
          role: located.role,
          input_type: located.input_type || '',
          text: located.text,
          href: located.href,
        };
      }

      case 'screenshot': {
        const { task, entry } = this._requireActive(key);
        await this._attachEntryDebugger(entry);
        const highlightRef = params.highlight_ref ? validateRef(params.highlight_ref) : null;
        let highlighted = false;
        if (highlightRef) {
          try {
            highlighted = Boolean(
              await this._evaluate(entry.tabId, buildHighlightExpression(highlightRef, true)),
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
          result = await this._sendCommand(entry.tabId, 'Page.captureScreenshot', shotParams);
        } finally {
          if (highlighted && highlightRef) {
            try {
              await this._evaluate(entry.tabId, buildHighlightExpression(highlightRef, false));
            } catch {
              // ignore restore errors
            }
          }
        }
        const b64 = String(result?.data || '');
        await this._syncEntryMeta(task, entry);
        return {
          url: entry.url,
          title: entry.title,
          content_b64: b64,
          format,
          size: estimateBase64Bytes(b64),
        };
      }

      case 'click': {
        const cleanRef = validateRef(params.ref);
        const { task, entry } = this._requireActive(key);
        await this._attachEntryDebugger(entry);
        const located = await this._evaluate(entry.tabId, buildLocateRefExpression(cleanRef));
        if (!located) {
          throw new Error(`未找到元素引用 '${cleanRef}'，请先刷新 browser_snapshot`);
        }
        const { x, y } = located;
        await this._sendCommand(entry.tabId, 'Input.dispatchMouseEvent', {
          type: 'mouseMoved',
          x,
          y,
          button: 'none',
        });
        await this._sendCommand(entry.tabId, 'Input.dispatchMouseEvent', {
          type: 'mousePressed',
          x,
          y,
          button: 'left',
          clickCount: 1,
        });
        await this._sendCommand(entry.tabId, 'Input.dispatchMouseEvent', {
          type: 'mouseReleased',
          x,
          y,
          button: 'left',
          clickCount: 1,
        });
        if (this.settleMs > 0) await sleep(this.settleMs);
        await this._waitForLoad(entry.tabId, 5000);
        await this._syncEntryMeta(task, entry);
        this._emit(key, 'page_updated', { url: entry.url, title: entry.title });
        return { url: entry.url, title: entry.title, clicked: cleanRef };
      }

      case 'hover': {
        const cleanRef = validateRef(params.ref);
        const { task, entry } = this._requireActive(key);
        await this._attachEntryDebugger(entry);
        const located = await this._evaluate(entry.tabId, buildLocateRefExpression(cleanRef));
        if (!located) {
          throw new Error(`未找到元素引用 '${cleanRef}'，请先刷新 browser_snapshot`);
        }
        await this._sendCommand(entry.tabId, 'Input.dispatchMouseEvent', {
          type: 'mouseMoved',
          x: located.x,
          y: located.y,
          button: 'none',
        });
        if (this.settleMs > 0) await sleep(Math.min(250, this.settleMs));
        await this._syncEntryMeta(task, entry);
        return { url: entry.url, title: entry.title, hovered: cleanRef };
      }

      case 'select': {
        const cleanRef = validateRef(params.ref);
        const values = Array.isArray(params.values)
          ? params.values
          : params.values !== undefined
            ? [params.values]
            : [];
        if (values.length === 0) {
          throw new Error('请至少提供一个下拉选项值或标签');
        }
        const { task, entry } = this._requireActive(key);
        await this._attachEntryDebugger(entry);
        const res = await this._evaluate(
          entry.tabId,
          buildSelectOptionExpression(cleanRef, values),
        );
        if (!res || !res.ok) {
          throw new Error(res?.error || `在元素 '${cleanRef}' 上选择下拉选项失败`);
        }
        if (this.settleMs > 0) await sleep(Math.min(250, this.settleMs));
        await this._syncEntryMeta(task, entry);
        return {
          url: entry.url,
          title: entry.title,
          ref: cleanRef,
          selected: res.selected || values,
        };
      }

      case 'navigate_history': {
        const act = String(params.action || '').trim().toLowerCase();
        if (act !== 'back' && act !== 'forward' && act !== 'reload') {
          throw new Error(`不支持的导航动作: ${act}`);
        }
        const { task, entry } = this._requireActive(key);
        await this._attachEntryDebugger(entry);
        if (act === 'reload') {
          entry.refs.clear();
          await this._sendCommand(entry.tabId, 'Page.reload', {});
        } else {
          const hist = await this._sendCommand(entry.tabId, 'Page.getNavigationHistory', {});
          const entries = Array.isArray(hist?.entries) ? hist.entries : [];
          const curIdx = Number(hist?.currentIndex);
          const targetIdx = act === 'back' ? curIdx - 1 : curIdx + 1;
          if (!Number.isFinite(curIdx) || targetIdx < 0 || targetIdx >= entries.length) {
            throw new Error(act === 'back' ? '当前已是第一页，无法后退' : '当前已是最新页，无法前进');
          }
          const target = entries[targetIdx];
          if (target?.url && !String(target.url).startsWith('about:')) {
            validateExtensionUrl(target.url);
          }
          entry.refs.clear();
          await this._sendCommand(entry.tabId, 'Page.navigateToHistoryEntry', {
            entryId: target.id,
          });
        }
        await this._waitForLoad(entry.tabId, 10000);
        if (this.settleMs > 0) await sleep(this.settleMs);
        await this._syncEntryMeta(task, entry);
        this._emit(key, 'page_updated', { url: entry.url, title: entry.title });
        return { url: entry.url, title: entry.title, action: act };
      }

      case 'tab_list': {
        const scope = String(params.scope || 'all').toLowerCase() === 'task' ? 'task' : 'all';
        return await this._listTabs(key, scope);
      }

      case 'tab_create': {
        const rawUrl = String(params.url || '').trim();
        const safeUrl = rawUrl ? validateExtensionUrl(rawUrl) : '';
        const { task, entry } = await this._createOwnedTab(key, safeUrl || 'about:blank');
        if (safeUrl) {
          await this._waitForLoad(entry.tabId, 10000);
          if (this.settleMs > 0) await sleep(this.settleMs);
          await this._syncEntryMeta(task, entry);
          this._emit(key, 'page_updated', { url: entry.url, title: entry.title });
        }
        return {
          tab_id: entry.tabId,
          url: entry.url,
          title: entry.title,
          owned: true,
          borrowed: false,
          created: true,
        };
      }

      case 'tab_select': {
        const tabId = Number(params.tab_id);
        const task = this.tasks.get(key);
        if (!task || !task.tabs.has(tabId)) {
          throw new Error(
            `标签页 #${params.tab_id} 不属于当前 AI 任务（如需操作用户已打开的标签页，请先调用 browser_tabs(action='borrow') 申请审批）`,
          );
        }
        const entry = task.tabs.get(tabId);
        task.activeTabId = tabId;
        await this._attachEntryDebugger(entry);
        await this._syncEntryMeta(task, entry);
        this._emit(key, 'page_updated', { url: entry.url, title: entry.title });
        return {
          tab_id: tabId,
          url: entry.url,
          title: entry.title,
          owned: entry.owned,
          borrowed: entry.borrowed,
          selected: true,
        };
      }

      case 'tab_close': {
        const tabId = Number(params.tab_id);
        const task = this.tasks.get(key);
        if (!task || !task.tabs.has(tabId)) {
          throw new Error(`标签页 #${params.tab_id} 不属于当前 AI 任务，无法关闭`);
        }
        const entry = task.tabs.get(tabId);
        if (entry.borrowed || !entry.owned) {
          throw new Error('该标签页为用户借用标签页，禁止直接关闭；请调用 tab_return 归还');
        }
        await this._detachQuietly(entry.tabId);
        const { hasActiveTab } = this._removeTabEntryLocal(key, entry.tabId);
        try {
          await this.chrome.tabs.remove(entry.tabId);
        } catch {
          // ignore already closed
        }
        this._emit(key, 'tab_closed', {
          tab_id: entry.tabId,
          has_active_tab: hasActiveTab,
          has_borrowed_tab: Boolean(this.tasks.get(key) && [...this.tasks.get(key).tabs.values()].some((e) => e.borrowed)),
        });
        return { closed: true, tab_id: entry.tabId, has_active_tab: hasActiveTab };
      }

      case 'tab_borrow':
        return await this._borrowTab(key, params.tab_id);

      case 'tab_return':
        return await this.returnBorrowedTab(key, params.tab_id ?? null);

      case 'type': {
        const cleanRef = validateRef(params.ref);
        const { task, entry } = this._requireActive(key);
        await this._attachEntryDebugger(entry);
        const res = await this._evaluate(
          entry.tabId,
          buildFocusAndSetValueExpression(cleanRef, params.text ?? ''),
        );
        if (!res || !res.ok) {
          throw new Error(res?.error || `向元素 '${cleanRef}' 输入文本失败`);
        }
        const submitted = Boolean(params.submit);
        if (submitted) {
          await this._dispatchKey(entry.tabId, parseKeySpec('Enter'));
          if (this.settleMs > 0) await sleep(this.settleMs);
          await this._waitForLoad(entry.tabId, 5000);
        }
        await this._syncEntryMeta(task, entry);
        return { url: entry.url, title: entry.title, typed: cleanRef, submitted };
      }

      case 'press': {
        const { task, entry } = this._requireActive(key);
        await this._attachEntryDebugger(entry);
        const cleanRef = params.ref ? validateRef(params.ref) : '';
        if (cleanRef) {
          const located = await this._evaluate(entry.tabId, buildLocateRefExpression(cleanRef));
          if (!located) {
            throw new Error(`未找到元素引用 '${cleanRef}'，请先刷新 browser_snapshot`);
          }
          await this._sendCommand(entry.tabId, 'Input.dispatchMouseEvent', {
            type: 'mousePressed',
            x: located.x,
            y: located.y,
            button: 'left',
            clickCount: 1,
          });
          await this._sendCommand(entry.tabId, 'Input.dispatchMouseEvent', {
            type: 'mouseReleased',
            x: located.x,
            y: located.y,
            button: 'left',
            clickCount: 1,
          });
        }
        const spec = parseKeySpec(params.key);
        await this._dispatchKey(entry.tabId, spec);
        if (spec.key === 'Enter') {
          if (this.settleMs > 0) await sleep(this.settleMs);
          await this._waitForLoad(entry.tabId, 5000);
        }
        await this._syncEntryMeta(task, entry);
        return { url: entry.url, title: entry.title, pressed: String(params.key), ref: cleanRef };
      }

      case 'scroll': {
        const { task, entry } = this._requireActive(key);
        await this._attachEntryDebugger(entry);
        const cleanRef = params.ref ? validateRef(params.ref) : null;
        const info = await this._evaluate(
          entry.tabId,
          buildScrollExpression(params.direction, params.amount, cleanRef),
        );
        if (info === null && cleanRef) {
          throw new Error(`未找到元素引用 '${cleanRef}'，请先刷新 browser_snapshot`);
        }
        await this._syncEntryMeta(task, entry);
        return {
          url: entry.url,
          title: entry.title,
          direction: String(params.direction || 'down').toLowerCase(),
          amount: Math.max(50, Math.min(5000, Math.round(Number(params.amount) || 600))),
          ...(info && typeof info === 'object' ? info : {}),
        };
      }

      case 'console_logs': {
        const { entry } = this._requireActive(key);
        const levelNorm = String(params.level || 'all').trim().toLowerCase();
        const clamped = Math.max(1, Math.min(200, Math.round(Number(params.limit) || 50)));
        const items = [...entry.consoleLogs];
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
        if (params.clear) entry.consoleLogs = [];
        return {
          url: sanitizeLogUrl(entry.url),
          title: entry.title,
          level: levelNorm || 'all',
          total_buffered: totalBuffered,
          error_count: errorCount,
          returned: selected.length,
          entries: selected,
        };
      }

      case 'network_logs': {
        const { entry } = this._requireActive(key);
        const statusNorm = String(params.status || 'all').trim().toLowerCase();
        const urlSub = String(params.url_contains || '').trim().toLowerCase();
        const rtypeNorm = String(params.resource_type || '').trim().toLowerCase();
        const clamped = Math.max(1, Math.min(200, Math.round(Number(params.limit) || 50)));
        const items = [...entry.networkLogs];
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
        if (params.clear) entry.networkLogs = [];
        return {
          url: sanitizeLogUrl(entry.url),
          title: entry.title,
          status_filter: statusNorm || 'all',
          total_buffered: totalBuffered,
          failed_count: failedCount,
          returned: selected.length,
          entries: selected,
        };
      }

      case 'focus':
        return await this.focusTask(key);

      case 'page_action_active_tab':
        return await this._getActiveTabInfoForPageAction(key);

      case 'page_action_read': {
        const { tab, existingEntry } = await this._resolveTargetTabForPageAction(key, params.tab_id ?? null);
        return await this._withEphemeralTabDebugger(tab, existingEntry, async (tabId, entry) => {
          const data = await this._evaluate(tabId, buildSnapshotExpression(params.max_chars));
          if (!data || typeof data !== 'object') {
            throw new Error('无法读取当前页面快照');
          }
          if (entry) {
            entry.refs.clear();
            for (const item of data.refs || []) {
              if (item?.ref) entry.refs.set(item.ref, item);
            }
            if (data.url) entry.url = String(data.url);
            if (data.title !== undefined) entry.title = String(data.title || '');
          }
          return { tab_id: tabId, ...data };
        });
      }

      case 'page_action_fill': {
        if (!Array.isArray(params.fields) || params.fields.length === 0 || params.fields.length > 20) {
          throw new Error('page_action_fill 必须提供 1–20 个待填写字段');
        }
        const { tab, existingEntry } = await this._resolveTargetTabForPageAction(key, params.tab_id ?? null);
        return await this._withEphemeralTabDebugger(tab, existingEntry, async (tabId) => {
          const result = await this._evaluate(tabId, buildPageFillExpression(params.fields));
          if (!result || typeof result !== 'object') {
            throw new Error('当前页面表单填写失败');
          }
          return { tab_id: tabId, ...result };
        });
      }

      case 'page_action_pick': {
        const { tab, existingEntry } = await this._resolveTargetTabForPageAction(key, params.tab_id ?? null);
        if (this.chrome.windows?.update && tab.windowId !== null && tab.windowId !== undefined) {
          try { await this.chrome.windows.update(tab.windowId, { focused: true }); } catch {}
        }
        if (this.chrome.tabs?.update) {
          try { await this.chrome.tabs.update(tab.id, { active: true }); } catch {}
        }
        return await this._withEphemeralTabDebugger(tab, existingEntry, async (tabId) => {
          const result = await this._evaluate(
            tabId,
            buildElementPickerExpression(params.prompt || '', params.timeout_ms ?? 20000),
          );
          if (!result || typeof result !== 'object') {
            throw new Error('页面元素点选未返回结果');
          }
          return { tab_id: tabId, ...result };
        });
      }

      case 'close_task':
        return await this.stopTask(key);

      default:
        throw new Error(`本机浏览器扩展不支持的命令: ${method}`);
    }
  }

  async _getActiveTabInfoForPageAction(sessionKey) {
    const task = this.tasks.get(sessionKey);
    let candidate = null;
    if (this.chrome.tabs?.query) {
      let activeList = [];
      try {
        activeList = (await this.chrome.tabs.query({ active: true, lastFocusedWindow: true })) || [];
      } catch {
        activeList = [];
      }
      if (!activeList.length) {
        try {
          activeList = (await this.chrome.tabs.query({ active: true })) || [];
        } catch {
          activeList = [];
        }
      }
      for (const tab of activeList) {
        if (typeof tab?.id !== 'number') continue;
        const ownerKey = this.tabToSession.get(tab.id);
        if (ownerKey && ownerKey !== sessionKey) continue;
        candidate = tab;
        break;
      }
    }
    if (!candidate) return { tab_id: null };
    const inTask = Boolean(task?.tabs.has(candidate.id));
    const url = String(candidate.url || '');
    return {
      tab_id: candidate.id,
      window_id: candidate.windowId ?? null,
      url,
      title: String(candidate.title || ''),
      in_task: inTask,
      borrowable: !inTask && isBorrowableUrl(url),
    };
  }

  async _resolveTargetTabForPageAction(sessionKey, rawTabId = null) {
    const task = this.tasks.get(sessionKey);
    let tab = null;
    if (rawTabId !== null && rawTabId !== undefined) {
      const tabId = Number(rawTabId);
      if (!Number.isInteger(tabId) || tabId < 0) {
        throw new Error(`无效的标签页 ID: ${rawTabId}`);
      }
      const ownerKey = this.tabToSession.get(tabId);
      if (ownerKey && ownerKey !== sessionKey) {
        throw new Error(`标签页 #${tabId} 正在被另一个 AI 任务使用`);
      }
      tab = await this.chrome.tabs.get(tabId);
      if (!tab || typeof tab.id !== 'number') {
        throw new Error(`未找到标签页 #${tabId}`);
      }
    } else {
      const info = await this._getActiveTabInfoForPageAction(sessionKey);
      if (info.tab_id === null) {
        throw new Error('当前没有可协作的活跃标签页');
      }
      tab = await this.chrome.tabs.get(info.tab_id);
      if (!tab || typeof tab.id !== 'number') {
        throw new Error('无法获取当前活跃标签页');
      }
    }
    validateExtensionUrl(tab.url || '');
    return { tab, existingEntry: task?.tabs.get(tab.id) || null };
  }

  async _withEphemeralTabDebugger(tab, existingEntry, fn) {
    if (existingEntry) {
      await this._attachEntryDebugger(existingEntry);
      return await fn(tab.id, existingEntry);
    }
    await this.chrome.debugger.attach({ tabId: tab.id }, '1.3');
    try {
      return await fn(tab.id, null);
    } finally {
      await this._detachQuietly(tab.id);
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
    const { task, entry } = this._requireActive(sessionKey);
    if (this.chrome.windows?.update && entry.windowId !== null && entry.windowId !== undefined) {
      await this.chrome.windows.update(entry.windowId, { focused: true });
    }
    await this.chrome.tabs.update(entry.tabId, { active: true });
    await this._syncEntryMeta(task, entry);
    return { focused: true, tab_id: entry.tabId, url: entry.url, title: entry.title };
  }

  async stopTask(sessionKey) {
    const entries = this._cleanupTaskLocal(sessionKey);
    if (entries.length === 0) return { closed: true };
    for (const entry of entries) {
      await this._detachQuietly(entry.tabId);
      // Ironclad rule: NEVER close borrowed user tabs when stopping/disconnecting/revoking.
      if (entry.owned && !entry.borrowed) {
        try {
          await this.chrome.tabs.remove(entry.tabId);
        } catch {
          // ignore already closed
        }
      }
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
    return [...this.tasks.values()].map((task) => {
      const active = this._getActiveEntry(task);
      const borrowedEntry = [...task.tabs.values()].find((e) => e.borrowed) || null;
      return {
        session_key: task.sessionKey,
        tab_id: active?.tabId ?? null,
        tab_count: task.tabs.size,
        borrowed: Boolean(borrowedEntry),
        borrowed_tab_id: borrowedEntry?.tabId ?? null,
        url: active?.url || '',
        title: active?.title || '',
        paused: Boolean(task.paused),
        attached: Boolean(active?.attached),
        updated_at: task.updatedAt,
      };
    });
  }
}
