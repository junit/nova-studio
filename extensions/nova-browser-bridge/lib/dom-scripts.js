/**
 * Pure JavaScript expression builders executed inside the AI task tab via CDP Runtime.evaluate.
 * Handles open Shadow DOM + same-origin iframe traversal (with cumulative frame offsets)
 * and preserves React/Vue controlled-input/select events.
 */

const FIND_DEEP_HELPER = `
    const findDeep = (root, visited = new Set()) => {
      if (!root || visited.has(root)) return null;
      visited.add(root);
      let direct = null;
      try { direct = root.querySelector('[data-nova-ref="' + targetRef + '"]'); } catch {}
      if (direct) return direct;
      let nodes = [];
      try { nodes = root.querySelectorAll('*'); } catch { nodes = []; }
      for (const node of nodes) {
        if (!node) continue;
        if (node.shadowRoot) {
          const found = findDeep(node.shadowRoot, visited);
          if (found) return found;
        }
        const nt = String(node.tagName || '').toUpperCase();
        if (nt === 'IFRAME' || nt === 'FRAME') {
          let frameDoc = null;
          try { frameDoc = node.contentDocument; } catch { frameDoc = null; }
          if (frameDoc) {
            const found = findDeep(frameDoc, visited);
            if (found) return found;
          }
        }
      }
      return null;
    };
`;

const FIND_DEEP_WITH_CHAIN_HELPER = `
    const findDeepWithChain = (root, chain = [], visited = new Set()) => {
      if (!root || visited.has(root)) return null;
      visited.add(root);
      let direct = null;
      try { direct = root.querySelector('[data-nova-ref="' + targetRef + '"]'); } catch {}
      if (direct) return { el: direct, chain };
      let nodes = [];
      try { nodes = root.querySelectorAll('*'); } catch { nodes = []; }
      for (const node of nodes) {
        if (!node) continue;
        if (node.shadowRoot) {
          const found = findDeepWithChain(node.shadowRoot, chain, visited);
          if (found) return found;
        }
        const nt = String(node.tagName || '').toUpperCase();
        if (nt === 'IFRAME' || nt === 'FRAME') {
          let frameDoc = null;
          try { frameDoc = node.contentDocument; } catch { frameDoc = null; }
          if (frameDoc) {
            const found = findDeepWithChain(frameDoc, [...chain, node], visited);
            if (found) return found;
          }
        }
      }
      return null;
    };
`;

export function buildSnapshotExpression(maxChars = 12000) {
  const limit = Math.max(500, Math.min(40000, Math.floor(Number(maxChars) || 12000)));
  return `(() => {
    const MAX_CHARS = ${limit};
    const MAX_REFS = 150;
    const SELECTOR = 'a,button,input,textarea,select,[role="button"],[role="link"],[role="tab"],[role="menuitem"],[role="checkbox"],[role="radio"],[contenteditable="true"],[tabindex]';
    const seen = new Set();
    const visitedRoots = new Set();
    const collected = [];
    const iframeTexts = [];
    const clearTags = (root, visited = new Set()) => {
      if (!root || visited.has(root)) return;
      visited.add(root);
      let oldTagged = [];
      try { oldTagged = root.querySelectorAll('[data-nova-ref]'); } catch { oldTagged = []; }
      for (const el of oldTagged) {
        el.removeAttribute('data-nova-ref');
      }
      let all = [];
      try { all = root.querySelectorAll('*'); } catch { all = []; }
      for (const node of all) {
        if (!node) continue;
        if (node.shadowRoot) clearTags(node.shadowRoot, visited);
        const nt = String(node.tagName || '').toUpperCase();
        if (nt === 'IFRAME' || nt === 'FRAME') {
          let frameDoc = null;
          try { frameDoc = node.contentDocument; } catch { frameDoc = null; }
          if (frameDoc) clearTags(frameDoc, visited);
        }
      }
    };
    const walk = (root) => {
      if (!root || visitedRoots.has(root) || collected.length >= MAX_REFS * 2) return;
      visitedRoots.add(root);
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
        if (!node) continue;
        if (node.shadowRoot) walk(node.shadowRoot);
        const nt = String(node.tagName || '').toUpperCase();
        if (nt === 'IFRAME' || nt === 'FRAME') {
          let frameDoc = null;
          try { frameDoc = node.contentDocument; } catch { frameDoc = null; }
          if (frameDoc) {
            try {
              const fText = frameDoc.body && frameDoc.body.innerText ? String(frameDoc.body.innerText).trim() : '';
              if (fText) iframeTexts.push(fText.slice(0, 4000));
            } catch {}
            walk(frameDoc);
          }
        }
      }
    };
    clearTags(document);
    walk(document);
    const refs = [];
    let idx = 0;
    for (const el of collected) {
      if (refs.length >= MAX_REFS) break;
      if (el.disabled || el.getAttribute('aria-hidden') === 'true') continue;
      const rect = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
      if (!rect || rect.width < 2 || rect.height < 2) continue;
      const win = (el.ownerDocument && el.ownerDocument.defaultView) || window;
      const style = win.getComputedStyle ? win.getComputedStyle(el) : null;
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
      const inputType = tag === 'input' ? String(el.getAttribute('type') || 'text').toLowerCase() : '';
      const isPassword = tag === 'input' && inputType === 'password';
      let rawText = el.getAttribute('aria-label') || el.getAttribute('title') || el.innerText || el.getAttribute('placeholder') || '';
      if (!isPassword && !rawText && (tag === 'input' || tag === 'textarea' || tag === 'select')) {
        rawText = el.value || '';
      }
      if (tag === 'select' && !isPassword) {
        const selOpt = el.options && el.selectedIndex >= 0 ? el.options[el.selectedIndex] : null;
        const selLabel = selOpt ? String(selOpt.text || selOpt.value || '').trim() : '';
        if (selLabel && !rawText) rawText = selLabel;
        else if (selLabel && rawText.length < 80) rawText = rawText + ' (当前: ' + selLabel + ')';
      }
      if (isPassword) rawText = '[密码输入框]';
      const text = String(rawText || '').replace(/\\s+/g, ' ').trim().slice(0, 120);
      const href = tag === 'a' ? String(el.getAttribute('href') || '').slice(0, 200) : '';
      refs.push({ ref, tag, role, input_type: inputType, text, href });
    }
    let bodyText = (document.body && document.body.innerText) ? String(document.body.innerText).trim() : '';
    if (iframeTexts.length > 0 && bodyText.length < MAX_CHARS) {
      bodyText = (bodyText ? bodyText + '\\n\\n' : '') + '[同源 iframe 内容]\\n' + iframeTexts.join('\\n---\\n');
    }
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
    ${FIND_DEEP_WITH_CHAIN_HELPER}
    const found = findDeepWithChain(document);
    if (!found) return null;
    const { el, chain } = found;
    for (const frameEl of chain) {
      try { frameEl.scrollIntoView({ behavior: 'instant', block: 'center', inline: 'center' }); } catch {}
    }
    try { el.scrollIntoView({ behavior: 'instant', block: 'center', inline: 'center' }); } catch {}
    let offsetX = 0;
    let offsetY = 0;
    for (const frameEl of chain) {
      const fRect = frameEl.getBoundingClientRect();
      offsetX += fRect.left + (frameEl.clientLeft || 0);
      offsetY += fRect.top + (frameEl.clientTop || 0);
    }
    const rect = el.getBoundingClientRect();
    const tag = String(el.tagName || '').toLowerCase();
    const role = el.getAttribute('role') || (tag === 'a' ? 'link' : tag === 'input' ? (el.getAttribute('type') || 'textbox') : tag);
    const inputType = tag === 'input' ? String(el.getAttribute('type') || 'text').toLowerCase() : '';
    const isPassword = tag === 'input' && inputType === 'password';
    const text = isPassword
      ? '[密码输入框]'
      : String(el.getAttribute('aria-label') || el.innerText || el.getAttribute('placeholder') || el.value || '').replace(/\\s+/g, ' ').trim().slice(0, 120);
    return {
      ref: targetRef,
      tag,
      role,
      input_type: inputType,
      text,
      href: tag === 'a' ? String(el.getAttribute('href') || '').slice(0, 200) : '',
      x: Math.round(offsetX + rect.left + rect.width / 2),
      y: Math.round(offsetY + rect.top + rect.height / 2),
      width: Math.round(rect.width),
      height: Math.round(rect.height),
      in_iframe: chain.length > 0,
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
    ${FIND_DEEP_HELPER}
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
    ${FIND_DEEP_HELPER}
    const el = findDeep(document);
    if (!el) return { ok: false, error: '未找到元素引用 ' + targetRef + '，请先刷新 browser_snapshot' };
    try { el.scrollIntoView({ behavior: 'instant', block: 'center' }); } catch {}
    try { el.focus(); } catch {}
    const win = (el.ownerDocument && el.ownerDocument.defaultView) || window;
    const tag = String(el.tagName || '').toLowerCase();
    if (tag === 'input' || tag === 'textarea') {
      const proto = tag === 'textarea'
        ? (win.HTMLTextAreaElement ? win.HTMLTextAreaElement.prototype : HTMLTextAreaElement.prototype)
        : (win.HTMLInputElement ? win.HTMLInputElement.prototype : HTMLInputElement.prototype);
      const desc = Object.getOwnPropertyDescriptor(proto, 'value');
      if (desc && desc.set) desc.set.call(el, val);
      else el.value = val;
      const Ev = win.Event || Event;
      el.dispatchEvent(new Ev('input', { bubbles: true }));
      el.dispatchEvent(new Ev('change', { bubbles: true }));
    } else if (el.getAttribute('contenteditable') === 'true' || el.isContentEditable) {
      el.textContent = val;
      const Ev = win.Event || Event;
      el.dispatchEvent(new Ev('input', { bubbles: true }));
    } else {
      return { ok: false, error: '目标元素不可输入文本: <' + tag + '>' };
    }
    return { ok: true, url: String(location.href || ''), title: String(document.title || '') };
  })()`;
}

export function buildSelectOptionExpression(ref, values) {
  const safeRef = JSON.stringify(String(ref || '').trim());
  const arr = Array.isArray(values) ? values.map((v) => String(v ?? '')) : [String(values ?? '')];
  const safeVals = JSON.stringify(arr);
  return `(() => {
    const targetRef = ${safeRef};
    const wanted = ${safeVals};
    ${FIND_DEEP_HELPER}
    const el = findDeep(document);
    if (!el) return { ok: false, error: '未找到元素引用 ' + targetRef + '，请先刷新 browser_snapshot' };
    const tag = String(el.tagName || '').toLowerCase();
    if (tag !== 'select') {
      return { ok: false, error: '目标元素不是下拉框 <select>: <' + tag + '>' };
    }
    try { el.scrollIntoView({ behavior: 'instant', block: 'center' }); } catch {}
    try { el.focus(); } catch {}
    const options = Array.from(el.options || []);
    const matched = [];
    if (el.multiple) {
      for (const opt of options) opt.selected = false;
      for (const v of wanted) {
        const hit = options.find((opt) => opt.value === v || String(opt.text || '').trim() === v || String(opt.label || '').trim() === v);
        if (hit) {
          hit.selected = true;
          matched.push(hit.value);
        }
      }
    } else {
      const targetVal = wanted[0];
      const hit = options.find((opt) => opt.value === targetVal || String(opt.text || '').trim() === targetVal || String(opt.label || '').trim() === targetVal);
      if (hit) {
        for (const opt of options) opt.selected = (opt === hit);
        el.value = hit.value;
        matched.push(hit.value);
      }
    }
    if (matched.length === 0) {
      const sample = options.slice(0, 10).map((o) => String(o.text || o.value || '').trim()).filter(Boolean).join(', ');
      return { ok: false, error: '未匹配到下拉选项 ' + JSON.stringify(wanted) + (sample ? '（可选: ' + sample + '）' : '') };
    }
    const win = (el.ownerDocument && el.ownerDocument.defaultView) || window;
    const Ev = win.Event || Event;
    el.dispatchEvent(new Ev('input', { bubbles: true }));
    el.dispatchEvent(new Ev('change', { bubbles: true }));
    return { ok: true, selected: matched, url: String(location.href || ''), title: String(document.title || '') };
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
    ${FIND_DEEP_HELPER}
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

export function buildPageFillExpression(fields) {
  const safeItems = (Array.isArray(fields) ? fields : []).slice(0, 20).map((item) => ({
    target: String(item?.target ?? '').trim(),
    value: String(item?.value ?? ''),
  }));
  const safeFieldsJson = JSON.stringify(safeItems);
  return `(() => {
    const items = ${safeFieldsJson};
    const SENSITIVE_AUTOCOMPLETE_RE = /(current-password|new-password|cc-number|cc-csc)/i;
    const REF_RE = /^e\\d+$/;
    const collectControls = (root, out = [], visited = new Set()) => {
      if (!root || visited.has(root)) return out;
      visited.add(root);
      let list = [];
      try { list = root.querySelectorAll('input,textarea,select,[contenteditable="true"]'); } catch { list = []; }
      for (const el of list) {
        if (!el || el.disabled) continue;
        out.push(el);
      }
      let all = [];
      try { all = root.querySelectorAll('*'); } catch { all = []; }
      for (const node of all) {
        if (!node) continue;
        if (node.shadowRoot) collectControls(node.shadowRoot, out, visited);
        const nt = String(node.tagName || '').toUpperCase();
        if (nt === 'IFRAME' || nt === 'FRAME') {
          let frameDoc = null;
          try { frameDoc = node.contentDocument; } catch { frameDoc = null; }
          if (frameDoc) collectControls(frameDoc, out, visited);
        }
      }
      return out;
    };
    const getLabelText = (el) => {
      const doc = el.ownerDocument || document;
      const parts = [];
      const elId = el.getAttribute && el.getAttribute('id');
      if (elId && doc.querySelector) {
        try {
          const forLabel = doc.querySelector('label[for="' + String(elId).replace(/"/g, '\\\\"') + '"]');
          if (forLabel && forLabel.innerText) parts.push(String(forLabel.innerText).trim());
        } catch {}
      }
      try {
        const parentLabel = el.closest ? el.closest('label') : null;
        if (parentLabel && parentLabel.innerText) parts.push(String(parentLabel.innerText).trim());
      } catch {}
      const aria = el.getAttribute ? el.getAttribute('aria-label') : '';
      if (aria) parts.push(String(aria).trim());
      const ph = el.getAttribute ? el.getAttribute('placeholder') : '';
      if (ph) parts.push(String(ph).trim());
      return parts.filter(Boolean);
    };
    const findControl = (controls, rawTarget) => {
      const needle = String(rawTarget || '').trim();
      if (!needle) return null;
      const lower = needle.toLowerCase();
      if (REF_RE.test(needle)) {
        const byRef = controls.find((el) => el.getAttribute && el.getAttribute('data-nova-ref') === needle);
        if (byRef) return byRef;
      }
      const byIdOrName = controls.find((el) => {
        const id = String((el.getAttribute && el.getAttribute('id')) || '').trim().toLowerCase();
        const name = String((el.getAttribute && el.getAttribute('name')) || '').trim().toLowerCase();
        return (id && id === lower) || (name && name === lower);
      });
      if (byIdOrName) return byIdOrName;
      const exactLabel = controls.find((el) => getLabelText(el).some((t) => t.toLowerCase() === lower));
      if (exactLabel) return exactLabel;
      const fuzzyLabel = controls.find((el) => getLabelText(el).some((t) => t.toLowerCase().includes(lower)));
      return fuzzyLabel || null;
    };
    const controls = collectControls(document);
    const results = [];
    let filledCount = 0;
    for (const item of items) {
      const target = String(item.target || '').trim();
      const val = String(item.value ?? '');
      if (!target) {
        results.push({ target, ok: false, error: '目标字段标识不能为空' });
        continue;
      }
      const el = findControl(controls, target);
      if (!el) {
        results.push({ target, ok: false, error: '未匹配到可填写控件: ' + target });
        continue;
      }
      const tag = String(el.tagName || '').toLowerCase();
      const inputType = tag === 'input' ? String(el.getAttribute('type') || 'text').toLowerCase() : '';
      const autocomplete = String((el.getAttribute && el.getAttribute('autocomplete')) || '');
      if ((tag === 'input' && inputType === 'password') || SENSITIVE_AUTOCOMPLETE_RE.test(autocomplete)) {
        results.push({
          target,
          ok: false,
          blocked: true,
          tag,
          error: '禁止通过 page_action 填写密码或支付敏感输入框，请使用 browser_fill_secret',
        });
        continue;
      }
      const labels = getLabelText(el);
      const matchedLabel = String(labels[0] || el.getAttribute('name') || el.getAttribute('id') || tag).slice(0, 80);
      const win = (el.ownerDocument && el.ownerDocument.defaultView) || window;
      const Ev = win.Event || Event;
      try { el.scrollIntoView({ behavior: 'instant', block: 'center' }); } catch {}
      try { el.focus(); } catch {}
      if (tag === 'select') {
        const options = Array.from(el.options || []);
        const hit = options.find(
          (opt) => opt.value === val || String(opt.text || '').trim() === val || String(opt.label || '').trim() === val,
        );
        if (!hit) {
          results.push({ target, ok: false, tag, matched_label: matchedLabel, error: '未匹配到下拉选项: ' + val });
          continue;
        }
        for (const opt of options) opt.selected = opt === hit;
        el.value = hit.value;
        el.dispatchEvent(new Ev('input', { bubbles: true }));
        el.dispatchEvent(new Ev('change', { bubbles: true }));
      } else if (tag === 'input' && (inputType === 'checkbox' || inputType === 'radio')) {
        const truthy = ['true', '1', 'yes', 'on', 'checked'].includes(val.trim().toLowerCase());
        el.checked = truthy;
        el.dispatchEvent(new Ev('input', { bubbles: true }));
        el.dispatchEvent(new Ev('change', { bubbles: true }));
      } else if (tag === 'input' || tag === 'textarea') {
        const proto = tag === 'textarea'
          ? (win.HTMLTextAreaElement ? win.HTMLTextAreaElement.prototype : HTMLTextAreaElement.prototype)
          : (win.HTMLInputElement ? win.HTMLInputElement.prototype : HTMLInputElement.prototype);
        const desc = Object.getOwnPropertyDescriptor(proto, 'value');
        if (desc && desc.set) desc.set.call(el, val);
        else el.value = val;
        el.dispatchEvent(new Ev('input', { bubbles: true }));
        el.dispatchEvent(new Ev('change', { bubbles: true }));
        el.dispatchEvent(new Ev('blur', { bubbles: true }));
      } else if (el.getAttribute('contenteditable') === 'true' || el.isContentEditable) {
        el.innerText = val;
        el.dispatchEvent(new Ev('input', { bubbles: true }));
        el.dispatchEvent(new Ev('blur', { bubbles: true }));
      } else {
        results.push({ target, ok: false, tag, matched_label: matchedLabel, error: '目标元素不支持填写: <' + tag + '>' });
        continue;
      }
      filledCount += 1;
      results.push({ target, ok: true, tag, matched_label: matchedLabel });
    }
    return {
      url: String(location.href || ''),
      title: String(document.title || ''),
      filled_count: filledCount,
      total: items.length,
      results,
    };
  })()`;
}

export function buildElementPickerExpression(promptText = '', timeoutMs = 20000) {
  const safePrompt = JSON.stringify(
    String(promptText || '请点击页面上的目标元素（按 Esc 或点击右上角取消）').trim().slice(0, 200),
  );
  const clampedMs = Math.max(3000, Math.min(60000, Math.round(Number(timeoutMs) || 20000)));
  return `(() => new Promise((resolve) => {
    const prompt = ${safePrompt};
    const timeoutMs = ${clampedMs};
    try {
      for (const old of document.querySelectorAll('[data-nova-picker="1"]')) old.remove();
    } catch {}
    const banner = document.createElement('div');
    banner.setAttribute('data-nova-picker', '1');
    banner.style.cssText = 'position:fixed;top:12px;left:50%;transform:translateX(-50%);z-index:2147483647;display:flex;align-items:center;gap:10px;padding:8px 14px;border-radius:9999px;background:#0f172a;color:#f8fafc;font:13px/1.4 -apple-system,BlinkMacSystemFont,sans-serif;box-shadow:0 8px 24px rgba(15,23,42,.35);border:1px solid rgba(56,189,248,.5);';
    const label = document.createElement('span');
    label.textContent = prompt;
    const cancelBtn = document.createElement('button');
    cancelBtn.type = 'button';
    cancelBtn.textContent = '取消';
    cancelBtn.setAttribute('data-nova-picker-cancel', '1');
    cancelBtn.style.cssText = 'cursor:pointer;border:1px solid rgba(148,163,184,.5);background:transparent;color:#f8fafc;border-radius:9999px;padding:2px 10px;font-size:12px;';
    banner.appendChild(label);
    banner.appendChild(cancelBtn);

    const box = document.createElement('div');
    box.setAttribute('data-nova-picker', '1');
    box.style.cssText = 'position:fixed;z-index:2147483646;pointer-events:none;border:2px solid #0284c7;background:rgba(14,165,233,.12);border-radius:4px;display:none;box-sizing:border-box;';

    const hostRoot = document.body || document.documentElement;
    if (hostRoot) {
      hostRoot.appendChild(box);
      hostRoot.appendChild(banner);
    }

    let settled = false;
    let timer = null;
    const buildSelector = (el) => {
      if (!el || !el.tagName) return '';
      if (el.id) return '#' + String(el.id);
      const nameAttr = el.getAttribute && el.getAttribute('name');
      const tag = String(el.tagName).toLowerCase();
      if (nameAttr) return tag + '[name="' + String(nameAttr).replace(/"/g, '\\\\"') + '"]';
      const parts = [];
      let cur = el;
      let depth = 0;
      while (cur && cur.nodeType === 1 && depth < 4) {
        const curTag = String(cur.tagName).toLowerCase();
        if (cur.id) {
          parts.unshift('#' + String(cur.id));
          break;
        }
        let nth = 1;
        let sib = cur.previousElementSibling;
        while (sib) {
          if (String(sib.tagName).toLowerCase() === curTag) nth += 1;
          sib = sib.previousElementSibling;
        }
        parts.unshift(curTag + ':nth-of-type(' + nth + ')');
        cur = cur.parentElement;
        depth += 1;
      }
      return parts.join(' > ');
    };
    const cleanup = () => {
      if (timer !== null) {
        clearTimeout(timer);
        timer = null;
      }
      document.removeEventListener('mousemove', onMove, true);
      document.removeEventListener('click', onClick, true);
      document.removeEventListener('keydown', onKeyDown, true);
      try { banner.remove(); } catch {}
      try { box.remove(); } catch {}
    };
    const finish = (payload) => {
      if (settled) return;
      settled = true;
      cleanup();
      resolve({
        ...payload,
        url: String(location.href || ''),
        title: String(document.title || ''),
      });
    };
    const onMove = (ev) => {
      const target = ev.target;
      if (!target || target === box || target === banner || (banner.contains && banner.contains(target))) {
        box.style.display = 'none';
        return;
      }
      const rect = target.getBoundingClientRect ? target.getBoundingClientRect() : null;
      if (!rect || rect.width < 1 || rect.height < 1) {
        box.style.display = 'none';
        return;
      }
      box.style.display = 'block';
      box.style.left = rect.left + 'px';
      box.style.top = rect.top + 'px';
      box.style.width = rect.width + 'px';
      box.style.height = rect.height + 'px';
    };
    const onClick = (ev) => {
      const target = ev.target;
      if (target === cancelBtn || (cancelBtn.contains && cancelBtn.contains(target))) {
        ev.preventDefault();
        ev.stopPropagation();
        if (ev.stopImmediatePropagation) ev.stopImmediatePropagation();
        finish({ picked: false, reason: 'cancelled' });
        return;
      }
      if (!target || target === banner || (banner.contains && banner.contains(target)) || target === box) {
        return;
      }
      ev.preventDefault();
      ev.stopPropagation();
      if (ev.stopImmediatePropagation) ev.stopImmediatePropagation();
      const tag = String(target.tagName || '').toLowerCase();
      const inputType = tag === 'input' ? String(target.getAttribute('type') || 'text').toLowerCase() : '';
      const isPassword = tag === 'input' && inputType === 'password';
      const rawText = isPassword
        ? '[密码输入框]'
        : String(target.getAttribute('aria-label') || target.innerText || target.getAttribute('placeholder') || target.value || '')
            .replace(/\\s+/g, ' ')
            .trim()
            .slice(0, 200);
      const rect = target.getBoundingClientRect ? target.getBoundingClientRect() : { x: 0, y: 0, width: 0, height: 0 };
      finish({
        picked: true,
        element: {
          tag,
          role: String((target.getAttribute && target.getAttribute('role')) || ''),
          id: String((target.getAttribute && target.getAttribute('id')) || ''),
          name: String((target.getAttribute && target.getAttribute('name')) || ''),
          aria_label: String((target.getAttribute && target.getAttribute('aria-label')) || ''),
          placeholder: String((target.getAttribute && target.getAttribute('placeholder')) || ''),
          input_type: inputType,
          href: tag === 'a' ? String(target.getAttribute('href') || '').slice(0, 300) : '',
          text: rawText,
          selector: buildSelector(target),
          rect: {
            x: Math.round(rect.x || 0),
            y: Math.round(rect.y || 0),
            width: Math.round(rect.width || 0),
            height: Math.round(rect.height || 0),
          },
        },
      });
    };
    const onKeyDown = (ev) => {
      if (ev.key === 'Escape') {
        ev.preventDefault();
        ev.stopPropagation();
        finish({ picked: false, reason: 'cancelled' });
      }
    };
    document.addEventListener('mousemove', onMove, true);
    document.addEventListener('click', onClick, true);
    document.addEventListener('keydown', onKeyDown, true);
    timer = setTimeout(() => finish({ picked: false, reason: 'timeout' }), timeoutMs);
  }))()`;
}
