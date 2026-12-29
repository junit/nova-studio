/**
 * Resilient reverse WebSocket client matching core/agent/browser/local_hub.py.
 */

import {
  EXTENSION_VERSION,
  buildWsSubprotocols,
  computeReconnectDelayMs,
  isFatalCloseCode,
} from './protocol.js';

export class BridgeWsClient {
  /**
   * @param {{
   *   WebSocketImpl?: typeof WebSocket,
   *   getConfig: () => Promise<{ wsUrl: string, deviceToken: string } | null>,
   *   onRpc: (sessionKey: string, method: string, params: Record<string, any>) => Promise<any>,
   *   onTaskControl?: (sessionKey: string, action: string) => void,
   *   onStateChange?: (state: string, detail?: string) => void,
   *   onRevoked?: () => void,
   *   browserName?: string,
   * }} options
   */
  constructor({
    WebSocketImpl = globalThis.WebSocket,
    getConfig,
    onRpc,
    onTaskControl = null,
    onStateChange = null,
    onRevoked = null,
    browserName = 'Chrome',
  }) {
    this.WebSocketImpl = WebSocketImpl;
    this.getConfig = getConfig;
    this.onRpc = onRpc;
    this.onTaskControl = onTaskControl;
    this.onStateChange = onStateChange;
    this.onRevoked = onRevoked;
    this.browserName = browserName;

    this.state = 'unpaired';
    this.lastError = '';
    this.lastPongAt = 0;
    this.ws = null;
    this.attempt = 0;
    this.manualDisconnect = false;
    this.pingTimer = null;
    this.reconnectTimer = null;
    this.connecting = false;
  }

  _setState(next, detail = '') {
    this.state = next;
    this.lastError = detail || '';
    if (typeof this.onStateChange === 'function') {
      try {
        this.onStateChange(next, this.lastError);
      } catch {
        // ignore listener error
      }
    }
  }

  _clearTimers() {
    if (this.pingTimer !== null) {
      clearInterval(this.pingTimer);
      this.pingTimer = null;
    }
    if (this.reconnectTimer !== null) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
  }

  _startHeartbeat(intervalMs = 15000) {
    if (this.pingTimer !== null) clearInterval(this.pingTimer);
    const period = Math.max(5000, Math.min(25000, Number(intervalMs) || 15000));
    this.pingTimer = setInterval(() => {
      if (this.ws && this.ws.readyState === 1) {
        this._send({ type: 'ping', ts: Date.now() });
      }
    }, period);
  }

  _send(payload) {
    if (!this.ws || this.ws.readyState !== 1) return false;
    try {
      this.ws.send(JSON.stringify(payload));
      return true;
    } catch {
      return false;
    }
  }

  sendTaskEvent(sessionKey, event, extra = {}) {
    return this._send({
      type: 'task_event',
      session_key: String(sessionKey || ''),
      event: String(event || ''),
      ...extra,
    });
  }

  async connect({ resetBackoff = false } = {}) {
    if (resetBackoff) this.attempt = 0;
    this.manualDisconnect = false;
    if (this.connecting) return;
    if (this.ws && (this.ws.readyState === 0 || this.ws.readyState === 1)) {
      return;
    }
    this.connecting = true;
    this._clearTimers();
    try {
      const cfg = await this.getConfig();
      if (!cfg || !cfg.wsUrl || !cfg.deviceToken) {
        this._setState('unpaired', '');
        return;
      }
      this._setState(this.attempt > 0 ? 'reconnecting' : 'connecting', '');
      const socket = new this.WebSocketImpl(cfg.wsUrl, buildWsSubprotocols(cfg.deviceToken));
      this.ws = socket;

      socket.onopen = () => {
        if (this.ws !== socket) return;
        this._send({
          type: 'hello',
          extension_version: EXTENSION_VERSION,
          browser_name: this.browserName,
        });
      };

      socket.onmessage = (event) => {
        if (this.ws !== socket) return;
        let data;
        try {
          data = JSON.parse(String(event?.data || ''));
        } catch {
          return;
        }
        if (!data || typeof data !== 'object') return;
        void this._handleMessage(data);
      };

      socket.onerror = () => {
        if (this.ws !== socket) return;
        this.lastError = 'WebSocket 连接异常，正在准备重连';
      };

      socket.onclose = (event) => {
        if (this.ws !== socket) return;
        this.ws = null;
        this._clearTimers();
        const code = Number(event?.code || 1000);
        if (this.manualDisconnect) {
          this._setState('offline', '');
          return;
        }
        if (isFatalCloseCode(code)) {
          if (code === 4401) {
            this._setState('revoked', '设备授权已吊销或失效，请重新配对');
            if (typeof this.onRevoked === 'function') this.onRevoked();
          } else {
            this._setState('offline', '连接已被新会话替代');
          }
          return;
        }
        if (code === 1012) {
          this.attempt = 0;
          this._scheduleReconnect(event?.reason || '服务正在重启，正在快速重连', 500);
          return;
        }
        this._scheduleReconnect(event?.reason || '连接已断开，正在重连');
      };
    } catch (err) {
      this._scheduleReconnect(err instanceof Error ? err.message : '连接失败');
    } finally {
      this.connecting = false;
    }
  }

  _scheduleReconnect(reason = '', overrideDelayMs = null) {
    if (this.manualDisconnect || this.state === 'revoked') return;
    if (this.reconnectTimer !== null) return;
    const hasOverride = typeof overrideDelayMs === 'number' && Number.isFinite(overrideDelayMs) && overrideDelayMs >= 0;
    const delay = hasOverride ? Math.round(overrideDelayMs) : computeReconnectDelayMs(this.attempt);
    if (!hasOverride) {
      this.attempt += 1;
    }
    this._setState('reconnecting', reason);
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      void this.connect();
    }, delay);
  }

  async _handleMessage(data) {
    const type = String(data.type || '');
    if (type === 'hello_ack') {
      this.attempt = 0;
      this.lastPongAt = Date.now();
      this._setState('connected', '');
      this._startHeartbeat(data.heartbeat_interval_ms || 15000);
      return;
    }
    if (type === 'pong') {
      this.lastPongAt = Date.now();
      return;
    }
    if (type === 'task_control') {
      if (typeof this.onTaskControl === 'function') {
        this.onTaskControl(String(data.session_key || ''), String(data.action || ''));
      }
      return;
    }
    if (type === 'rpc_request') {
      const reqId = String(data.req_id || '');
      const sessionKey = String(data.session_key || '');
      const method = String(data.method || '');
      const params = data.params && typeof data.params === 'object' ? data.params : {};
      try {
        const result = await this.onRpc(sessionKey, method, params);
        this._send({
          type: 'rpc_response',
          req_id: reqId,
          ok: true,
          data: result ?? {},
        });
      } catch (err) {
        this._send({
          type: 'rpc_response',
          req_id: reqId,
          ok: false,
          error: err instanceof Error ? err.message : String(err || '未知错误'),
        });
      }
    }
  }

  async ensureConnected() {
    if (this.manualDisconnect || this.state === 'revoked') return;
    if (this.ws && this.ws.readyState === 1) {
      this._send({ type: 'ping', ts: Date.now() });
      return;
    }
    await this.connect();
  }

  disconnect() {
    this.manualDisconnect = true;
    this._clearTimers();
    const current = this.ws;
    this.ws = null;
    if (current) {
      try {
        current.close(1000, 'user disconnect');
      } catch {
        // ignore close error
      }
    }
  }
}
