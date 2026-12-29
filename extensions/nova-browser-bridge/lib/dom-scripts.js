/**
 * Pure JavaScript expression builders executed inside the AI task tab via CDP Runtime.evaluate.
 * Handles open Shadow DOM traversal and preserves React/Vue controlled-input events.
 */

export function buildSnapshotExpression(maxChars = 12000) {
  const limit = Math.max(500, Math.min(40000, Math.floor(Number(maxChars) || 12000)));
  return `(() => {
    const MAX_CHARS = ${limit};
    const MAX_REFS = 150;
    const SELECTOR = 'a,button,input,textarea,select,[role="button"],[role="link"],[role="tab"],[role="menuitem"],[role="checkbox"],[role="radio"],[contenteditable="true"],[tabindex]';
    const seen = new Set();
    const collected = [];
    const walk = (root) => {
      if (!root || collected.length >= MAX_REFS * 2) return;
      let list = [];
      try { list = root.querySelectorAll(SELECTOR); } catch { list = []; }
      for (const el of list) {
        if (seen.has(el)) continue;
        seen.add(el);
        collected.push(el);
      }
      let all = [];
      try { all = root.querySelectorAll('*'); } catch { all = []; }
      for (const node of all) {
        if (node && node.shadowRoot) walk(node.shadowRoot);
      }
    };
    const oldTagged = document.querySelectorAll('[data-nova-ref]');
    for (const el of oldTagged) {
      el.removeAttribute('data-nova-ref');
    }
    walk(document);
    const refs = [];
    let idx = 0;
    for (const el of collected) {
      if (refs.length >= MAX_REFS) break;
      if (el.disabled || el.getAttribute('aria-hidden') === 'true') continue;
      const rect = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
      if (!rect || rect.width < 2 || rect.height < 2) continue;
      const style = window.getComputedStyle ? window.getComputedStyle(el) : null;
      if (style && (style.visibility === 'hidden' || style.display === 'none' || Number(style.opacity) === 0)) continue;
      const tag = String(el.tagName || '').toLowerCase();
      if (tag === 'div' || tag === 'span') {
        const ti = el.getAttribute('tabindex');
        if (!el.getAttribute('role') && el.getAttribute('contenteditable') !== 'true' && (ti === null || Number(ti) < 0)) continue;
      }
      idx += 1;
      const ref = 'e' + idx;
      el.setAttribute('data-nova-ref', ref);
      const role = el.getAttribute('role') || (tag === 'a' ? 'link' : tag === 'input' ? (el.getAttribute('type') || 'textbox') : tag);
      const isPassword = tag === 'input' && String(el.getAttribute('type') || '').toLowerCase() === 'password';
      let rawText = el.getAttribute('aria-label') || el.getAttribute('title') || el.innerText || el.getAttribute('placeholder') || '';
      if (!isPassword && !rawText && (tag === 'input' || tag === 'textarea' || tag === 'select')) {
        rawText = el.value || '';
      }
      if (isPassword) rawText = '[密码输入框]';
      const text = String(rawText || '').replace(/\\s+/g, ' ').trim().slice(0, 120);
      const href = tag === 'a' ? String(el.getAttribute('href') || '').slice(0, 200) : '';
      refs.push({ ref, tag, role, text, href });
    }
    let bodyText = (document.body && document.body.innerText) ? String(document.body.innerText).trim() : '';
    if (bodyText.length > MAX_CHARS) {
      bodyText = bodyText.slice(0, MAX_CHARS) + '\\n...[页面正文已按字符上限截断]...';
    }
    const lines = bodyText ? [bodyText] : [];
    if (refs.length > 0) {
      lines.push('\\n[可交互元素索引]');
      for (const item of refs.slice(0, 80)) {
        const desc = item.text || item.href || item.tag;
        lines.push('- [' + item.ref + '] <' + item.role + '> ' + desc);
      }
    }
    return {
      url: String(location.href || ''),
      title: String(document.title || ''),
      content: lines.join('\\n'),
      refs,
    };
  })()`;
}

export function buildLocateRefExpression(ref) {
  const safeRef = JSON.stringify(String(ref || '').trim());
  return `(() => {
    const targetRef = ${safeRef};
    const findDeep = (root) => {
      if (!root) return null;
      const direct = root.querySelector('[data-nova-ref="' + targetRef + '"]');
      if (direct) return direct;
      for (const node of root.querySelectorAll('*')) {
        if (node && node.shadowRoot) {
          const found = findDeep(node.shadowRoot);
          if (found) return found;
        }
      }
      return null;
    };
    const el = findDeep(document);
    if (!el) return null;
    try { el.scrollIntoView({ behavior: 'instant', block: 'center', inline: 'center' }); } catch {}
    const rect = el.getBoundingClientRect();
    const tag = String(el.tagName || '').toLowerCase();
    const role = el.getAttribute('role') || (tag === 'a' ? 'link' : tag === 'input' ? (el.getAttribute('type') || 'textbox') : tag);
    const isPassword = tag === 'input' && String(el.getAttribute('type') || '').toLowerCase() === 'password';
    const text = isPassword
      ? '[密码输入框]'
      : String(el.getAttribute('aria-label') || el.innerText || el.getAttribute('placeholder') || el.value || '').replace(/\\s+/g, ' ').trim().slice(0, 120);
    return {
      ref: targetRef,
      tag,
      role,
      text,
      href: tag === 'a' ? String(el.getAttribute('href') || '').slice(0, 200) : '',
      x: Math.round(rect.left + rect.width / 2),
      y: Math.round(rect.top + rect.height / 2),
      width: Math.round(rect.width),
      height: Math.round(rect.height),
      url: String(location.href || ''),
      title: String(document.title || ''),
    };
  })()`;
}

export function buildHighlightExpression(ref, enable = true) {
  const safeRef = JSON.stringify(String(ref || '').trim());
  const flag = Boolean(enable);
  return `(() => {
    const targetRef = ${safeRef};
    const enable = ${flag};
    const findDeep = (root) => {
      if (!root) return null;
      const direct = root.querySelector('[data-nova-ref="' + targetRef + '"]');
      if (direct) return direct;
      for (const node of root.querySelectorAll('*')) {
        if (node && node.shadowRoot) {
          const found = findDeep(node.shadowRoot);
          if (found) return found;
        }
      }
      return null;
    };
    const el = findDeep(document);
    if (!el) return false;
    if (enable) {
      try { el.scrollIntoView({ behavior: 'instant', block: 'center' }); } catch {}
      el.dataset.novaPrevOutline = el.style.outline || '';
      el.style.outline = '4px solid #ef4444';
    } else {
      el.style.outline = el.dataset.novaPrevOutline || '';
      delete el.dataset.novaPrevOutline;
    }
    return true;
  })()`;
}

export function buildFocusAndSetValueExpression(ref, value) {
  const safeRef = JSON.stringify(String(ref || '').trim());
  const safeVal = JSON.stringify(String(value ?? ''));
  return `(() => {
    const targetRef = ${safeRef};
    const val = ${safeVal};
    const findDeep = (root) => {
      if (!root) return null;
      const direct = root.querySelector('[data-nova-ref="' + targetRef + '"]');
      if (direct) return direct;
      for (const node of root.querySelectorAll('*')) {
        if (node && node.shadowRoot) {
          const found = findDeep(node.shadowRoot);
          if (found) return found;
        }
      }
      return null;
    };
    const el = findDeep(document);
    if (!el) return { ok: false, error: '未找到元素引用 ' + targetRef + '，请先刷新 browser_snapshot' };
    try { el.scrollIntoView({ behavior: 'instant', block: 'center' }); } catch {}
    try { el.focus(); } catch {}
    const tag = String(el.tagName || '').toLowerCase();
    if (tag === 'input' || tag === 'textarea') {
      const proto = tag === 'textarea' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
      const desc = Object.getOwnPropertyDescriptor(proto, 'value');
      if (desc && desc.set) desc.set.call(el, val);
      else el.value = val;
      el.dispatchEvent(new Event('input', { bubbles: true }));
      el.dispatchEvent(new Event('change', { bubbles: true }));
    } else if (el.getAttribute('contenteditable') === 'true' || el.isContentEditable) {
      el.textContent = val;
      el.dispatchEvent(new Event('input', { bubbles: true }));
    } else {
      return { ok: false, error: '目标元素不可输入文本: <' + tag + '>' };
    }
    return { ok: true, url: String(location.href || ''), title: String(document.title || '') };
  })()`;
}

export function buildScrollExpression(direction = 'down', amount = 600, ref = null) {
  const allowed = new Set(['down', 'up', 'left', 'right', 'top', 'bottom']);
  const dir = allowed.has(String(direction || '').toLowerCase())
    ? String(direction).toLowerCase()
    : 'down';
  const clamped = Math.max(50, Math.min(5000, Math.round(Number(amount) || 600)));
  const safeRef = ref ? JSON.stringify(String(ref).trim()) : 'null';
  return `(() => {
    const dir = ${JSON.stringify(dir)};
    const amt = ${clamped};
    const targetRef = ${safeRef};
    const findDeep = (root) => {
      if (!root) return null;
      const direct = root.querySelector('[data-nova-ref="' + targetRef + '"]');
      if (direct) return direct;
      for (const node of root.querySelectorAll('*')) {
        if (node && node.shadowRoot) {
          const found = findDeep(node.shadowRoot);
          if (found) return found;
        }
      }
      return null;
    };
    if (targetRef) {
      const el = findDeep(document);
      if (!el) return null;
      if (dir === 'top') el.scrollTop = 0;
      else if (dir === 'bottom') el.scrollTop = el.scrollHeight;
      else if (dir === 'up') el.scrollBy(0, -amt);
      else if (dir === 'left') el.scrollBy(-amt, 0);
      else if (dir === 'right') el.scrollBy(amt, 0);
      else el.scrollBy(0, amt);
      return {
        url: String(location.href || ''),
        title: String(document.title || ''),
        direction: dir,
        amount: amt,
        scroll_y: Math.round(el.scrollTop || 0),
        scroll_height: Math.round(el.scrollHeight || 0),
        viewport_height: Math.round(el.clientHeight || 0),
      };
    }
    const maxH = Math.max(document.documentElement.scrollHeight || 0, (document.body && document.body.scrollHeight) || 0);
    if (dir === 'top') window.scrollTo(0, 0);
    else if (dir === 'bottom') window.scrollTo(0, maxH);
    else if (dir === 'up') window.scrollBy(0, -amt);
    else if (dir === 'left') window.scrollBy(-amt, 0);
    else if (dir === 'right') window.scrollBy(amt, 0);
    else window.scrollBy(0, amt);
    return {
      url: String(location.href || ''),
      title: String(document.title || ''),
      direction: dir,
      amount: amt,
      scroll_y: Math.round(window.scrollY || 0),
      scroll_height: Math.round(maxH),
      viewport_height: Math.round(window.innerHeight || 0),
    };
  })()`;
}
