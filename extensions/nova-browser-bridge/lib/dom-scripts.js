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
