/**
 * Pure protocol, URL guard, pairing parser, and keyboard mapping helpers
 * shared between the MV3 service worker and Node contract tests.
 */

export const PROTOCOL_VERSION = 1;
export const EXTENSION_VERSION = '0.2.0';
export const WS_SUBPROTOCOL = 'nova-browser-v1';
export const WS_AUTH_SUBPROTOCOL_PREFIX = 'nova-browser-auth.';

const BLOCKED_SCHEMES = new Set([
  'chrome:',
  'edge:',
  'file:',
  'javascript:',
  'data:',
  'blob:',
  'about:',
  'chrome-extension:',
  'moz-extension:',
  'devtools:',
  'view-source:',
]);

const SENSITIVE_QUERY_KEYS_RE =
  /(token|key|secret|password|passwd|auth|sig|signature|cookie|session|jwt|ticket)/i;

const NAMED_KEYS = {
  enter: { key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13, text: '\r' },
  return: { key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13, text: '\r' },
  escape: { key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27, text: '' },
  esc: { key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27, text: '' },
  tab: { key: 'Tab', code: 'Tab', windowsVirtualKeyCode: 9, text: '' },
  backspace: { key: 'Backspace', code: 'Backspace', windowsVirtualKeyCode: 8, text: '' },
  delete: { key: 'Delete', code: 'Delete', windowsVirtualKeyCode: 46, text: '' },
  space: { key: ' ', code: 'Space', windowsVirtualKeyCode: 32, text: ' ' },
  arrowup: { key: 'ArrowUp', code: 'ArrowUp', windowsVirtualKeyCode: 38, text: '' },
  arrowdown: { key: 'ArrowDown', code: 'ArrowDown', windowsVirtualKeyCode: 40, text: '' },
  arrowleft: { key: 'ArrowLeft', code: 'ArrowLeft', windowsVirtualKeyCode: 37, text: '' },
  arrowright: { key: 'ArrowRight', code: 'ArrowRight', windowsVirtualKeyCode: 39, text: '' },
  pageup: { key: 'PageUp', code: 'PageUp', windowsVirtualKeyCode: 33, text: '' },
  pagedown: { key: 'PageDown', code: 'PageDown', windowsVirtualKeyCode: 34, text: '' },
  home: { key: 'Home', code: 'Home', windowsVirtualKeyCode: 36, text: '' },
  end: { key: 'End', code: 'End', windowsVirtualKeyCode: 35, text: '' },
};

const MODIFIER_BITS = {
  alt: 1,
  ctrl: 2,
  control: 2,
  meta: 4,
  cmd: 4,
  command: 4,
  shift: 8,
};

export function buildWsSubprotocols(deviceToken) {
  const clean = String(deviceToken || '').trim();
  if (!clean) {
    throw new Error('设备令牌不能为空');
  }
  return [WS_SUBPROTOCOL, `${WS_AUTH_SUBPROTOCOL_PREFIX}${clean}`];
}

export function normalizeServerOrigin(rawServer) {
  const trimmed = String(rawServer || '').trim();
  if (!trimmed) return '';
  let parsed;
  try {
    parsed = new URL(trimmed);
  } catch {
    throw new Error('服务器地址格式无效，请填写完整的 http:// 或 https:// 地址');
  }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
    throw new Error('服务器地址仅支持 http:// 或 https:// 协议');
  }
  return parsed.origin;
}

export function deriveWsUrl(serverOrigin, wsPath = '/api/agent/local-browser/ws') {
  const origin = normalizeServerOrigin(serverOrigin);
  if (!origin) {
    throw new Error('缺少有效的服务器地址');
  }
  const parsed = new URL(origin);
  const wsProto = parsed.protocol === 'https:' ? 'wss:' : 'ws:';
  const cleanPath = String(wsPath || '/api/agent/local-browser/ws').startsWith('/')
    ? String(wsPath || '/api/agent/local-browser/ws')
    : `/${wsPath}`;
  return `${wsProto}//${parsed.host}${cleanPath}`;
}

export function parsePairingInput(rawInput, fallbackServer = '') {
  const text = String(rawInput || '').trim();
  if (!text) {
    throw new Error('请粘贴配对包或配对码');
  }
  if (text.startsWith('{')) {
    let parsed;
    try {
      parsed = JSON.parse(text);
    } catch {
      throw new Error('配对包 JSON 格式无效，请重新从设置页复制');
    }
    const code = String(parsed?.code || parsed?.pairing_code || '').trim();
    if (!code) {
      throw new Error('配对包中缺少 pairing_code');
    }
    const rawServer = String(parsed?.server || parsed?.server_origin || fallbackServer || '').trim();
    const serverOrigin = rawServer ? normalizeServerOrigin(rawServer) : '';
    const exchangeUrl = String(parsed?.exchange_url || '').trim()
      || (serverOrigin ? `${serverOrigin}/api/agent/local-browser/pair/exchange` : '');
    if (!exchangeUrl) {
      throw new Error('配对包缺少服务器地址，请在下方填写服务器地址');
    }
    const resolvedOrigin = serverOrigin || normalizeServerOrigin(exchangeUrl);
    const rawWsUrl = String(parsed?.ws_url || '').trim();
    const wsUrl = rawWsUrl && (rawWsUrl.startsWith('ws://') || rawWsUrl.startsWith('wss://'))
      ? rawWsUrl
      : deriveWsUrl(resolvedOrigin);
    return { code, serverOrigin: resolvedOrigin, exchangeUrl, wsUrl };
  }

  const serverOrigin = normalizeServerOrigin(fallbackServer);
  if (!serverOrigin) {
    throw new Error('仅填写配对码时，请在下方填写 Nova Studio 服务器地址');
  }
  return {
    code: text,
    serverOrigin,
    exchangeUrl: `${serverOrigin}/api/agent/local-browser/pair/exchange`,
    wsUrl: deriveWsUrl(serverOrigin),
  };
}

export function validateExtensionUrl(rawUrl) {
  const urlStr = String(rawUrl || '').trim();
  if (!urlStr || urlStr.length > 4096 || urlStr.includes('\\')) {
    throw new Error('浏览器 URL 格式无效或超过长度限制');
  }
  for (let i = 0; i < urlStr.length; i++) {
    const code = urlStr.charCodeAt(i);
    if (code < 33 || code === 127) {
      throw new Error('浏览器 URL 包含非法控制字符');
    }
  }
  let parsed;
  try {
    parsed = new URL(urlStr);
  } catch {
    throw new Error('浏览器 URL 格式无效');
  }
  if (BLOCKED_SCHEMES.has(parsed.protocol) || (parsed.protocol !== 'http:' && parsed.protocol !== 'https:')) {
    throw new Error(`本机扩展禁止访问非 HTTP/HTTPS 协议地址: ${parsed.protocol || 'unknown'}`);
  }
  if (!parsed.hostname || parsed.username || parsed.password) {
    throw new Error('浏览器 URL 必须包含有效主机名且不能携带内嵌凭据');
  }
  return parsed.toString();
}

export function sanitizeLogUrl(rawUrl) {
  const text = String(rawUrl || '').trim();
  if (!text) return '';
  if (text.startsWith('data:') || text.startsWith('blob:')) {
    return `${text.split(':', 1)[0]}:[omitted]`;
  }
  let parsed;
  try {
    parsed = new URL(text);
  } catch {
    return text.slice(0, 400);
  }
  parsed.username = '';
  parsed.password = '';
  parsed.hash = '';
  if (parsed.search) {
    const nextParams = new URLSearchParams();
    for (const [k, v] of parsed.searchParams.entries()) {
      nextParams.append(k, SENSITIVE_QUERY_KEYS_RE.test(k) ? '[REDACTED]' : v);
    }
    parsed.search = nextParams.toString();
  }
  return parsed.toString().slice(0, 400);
}

export function parseKeySpec(keySpec) {
  const raw = String(keySpec || '').trim();
  if (!raw) {
    throw new Error('按键名称不能为空');
  }
  const parts = raw.split('+').map((s) => s.trim()).filter(Boolean);
  if (parts.length === 0) {
    throw new Error('按键名称不能为空');
  }
  let modifiers = 0;
  let mainToken = parts[parts.length - 1];
  for (let i = 0; i < parts.length - 1; i++) {
    const bit = MODIFIER_BITS[parts[i].toLowerCase()];
    if (!bit) {
      throw new Error(`不支持的修饰键: ${parts[i]}`);
    }
    modifiers |= bit;
  }

  const named = NAMED_KEYS[mainToken.toLowerCase()];
  if (named) {
    return {
      key: named.key,
      code: named.code,
      windowsVirtualKeyCode: named.windowsVirtualKeyCode,
      modifiers,
      text: modifiers & ~8 ? '' : named.text,
    };
  }
  if (mainToken.length === 1) {
    const upper = mainToken.toUpperCase();
    const isLetter = upper >= 'A' && upper <= 'Z';
    const isDigit = mainToken >= '0' && mainToken <= '9';
    const keyChar = isLetter ? (modifiers & 8 ? upper : mainToken.toLowerCase()) : mainToken;
    const code = isLetter ? `Key${upper}` : isDigit ? `Digit${mainToken}` : '';
    const vk = upper.charCodeAt(0);
    return {
      key: keyChar,
      code,
      windowsVirtualKeyCode: vk,
      modifiers,
      text: modifiers & (1 | 2 | 4) ? '' : keyChar,
    };
  }
  return {
    key: mainToken,
    code: mainToken,
    windowsVirtualKeyCode: 0,
    modifiers,
    text: '',
  };
}

export function computeReconnectDelayMs(attempt) {
  const n = Math.max(0, Math.min(5, Number.isFinite(attempt) ? Math.floor(attempt) : 0));
  return Math.min(30000, 1000 * Math.pow(2, n));
}

export function isFatalCloseCode(code) {
  return code === 4401 || code === 4409;
}

export function extractDisplayHost(rawUrl) {
  try {
    const parsed = new URL(String(rawUrl || ''));
    if (parsed.protocol === 'http:' || parsed.protocol === 'https:') {
      return parsed.hostname;
    }
  } catch {
    // ignore invalid URL
  }
  return '';
}
