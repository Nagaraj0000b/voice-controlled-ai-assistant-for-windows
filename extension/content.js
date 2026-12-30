/**
 * Voice-Controlled AI Assistant for Windows — MV3 Content Script (v1.1.0)
 *
 * Provides fast, read-safe DOM inspection (`read_dom`), clicking (`dom_click`),
 * and typing (`dom_type`) inside normal HTTP/HTTPS tabs without screenshots.
 * Security: NEVER reads or transmits `input[type="password"]` values!
 */

(() => {
  if (globalThis.__voiceControlledAIAssistantContentLoaded) return;
  globalThis.__voiceControlledAIAssistantContentLoaded = true;

  /** @type {Map<string, Element>} */
  const refMap = new Map();
  let nextRefId = 1;

  /**
   * Return true when an element is actually rendered and visible inside the page.
   * @param {Element} el
   * @returns {boolean}
   */
  function isVisible(el) {
    if (!(el instanceof HTMLElement)) return false;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || Number.parseFloat(style.opacity || '1') === 0) {
      return false;
    }
    const r = el.getBoundingClientRect();
    return r.width >= 6 && r.height >= 6 && r.bottom >= 0 && r.right >= 0;
  }

  /**
   * Build a clean human-readable label for an interactive element without exposing secrets.
   * @param {Element} el
   * @returns {string}
   */
  function getLabel(el) {
    const aria = (el.getAttribute('aria-label') || '').trim();
    const placeholder = (el.getAttribute('placeholder') || '').trim();
    const title = (el.getAttribute('title') || '').trim();
    const text = (el.textContent || '').replace(/\s+/g, ' ').trim();
    const raw = aria || text || placeholder || title || (el.getAttribute('name') || '').trim();
    return raw.slice(0, 120);
  }

  /**
   * Score token overlap between a user query and a candidate label/metadata string.
   * @param {string} query
   * @param {string} hay
   * @returns {number}
   */
  function matchScore(query, hay) {
    const q = query.trim().toLowerCase();
    const h = hay.trim().toLowerCase();
    if (!q || !h) return 0;
    if (h === q) return 100;
    if (h.startsWith(q)) return 85;
    if (h.includes(q)) return 70;
    const tokens = q.split(/[^a-z0-9]+/).filter((t) => t.length >= 2);
    if (!tokens.length) return 0;
    let hits = 0;
    for (const tok of tokens) {
      if (h.includes(tok)) hits += 1;
    }
    if (hits === 0) return 0;
    return Math.round((hits / tokens.length) * 60);
  }

  const INTERACTIVE_SELECTOR = [
    'a[href]',
    'button',
    'input:not([type="hidden"])',
    'textarea',
    'select',
    '[role="button"]',
    '[role="link"]',
    '[role="tab"]',
    '[role="menuitem"]',
    '[role="searchbox"]',
    '[contenteditable="true"]',
    'ytd-video-renderer a#video-title',
  ].join(', ');

  /**
   * Return a token-budgeted accessibility/interactive map of the current page.
   * @param {number} maxElements
   */
  function readDom(maxElements = 60) {
    refMap.clear();
    nextRefId = 1;
    const cap = Math.max(5, Math.min(120, Number(maxElements) || 60));
    const candidates = Array.from(document.querySelectorAll(INTERACTIVE_SELECTOR));
    const elements = [];

    for (const el of candidates) {
      if (elements.length >= cap) break;
      if (!isVisible(el)) continue;
      const tag = el.tagName.toLowerCase();
      const inputType = (el.getAttribute('type') || '').toLowerCase();
      if (inputType === 'password') {
        elements.push({
          ref: null,
          tag,
          role: 'password_masked',
          label: '[PASSWORD FIELD — MASKED]',
          in_viewport: true,
        });
        continue;
      }
      const label = getLabel(el);
      if (!label && tag !== 'input' && tag !== 'textarea') continue;
      const rect = el.getBoundingClientRect();
      const inViewport = rect.top >= -40 && rect.top <= window.innerHeight + 40;
      const ref = `e${nextRefId++}`;
      refMap.set(ref, el);
      const entry = {
        ref,
        tag,
        role: el.getAttribute('role') || inputType || tag,
        label,
        in_viewport: inViewport,
      };
      if (tag === 'a' && el instanceof HTMLAnchorElement && el.href) {
        entry.href = el.href.slice(0, 180);
      }
      elements.push(entry);
    }

    const bodyText = (document.body?.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 1200);
    return {
      url: location.href,
      title: document.title,
      elements,
      element_count: elements.length,
      text_preview: bodyText,
    };
  }

  /**
   * Resolve an element by cached `ref` or best semantic text/label match.
   * @param {string | undefined} ref
   * @param {string | undefined} target
   * @param {string | undefined} selector
   * @param {boolean} inputsOnly
   * @returns {Element | null}
   */
  function findElement(ref, target, selector, inputsOnly = false) {
    if (ref && refMap.has(ref)) {
      const cached = refMap.get(ref);
      if (cached && cached.isConnected) return cached;
    }
    if (selector) {
      try {
        const direct = document.querySelector(selector);
        if (direct && isVisible(direct)) return direct;
      } catch {}
    }
    if (!target) return null;

    const querySelector = inputsOnly
      ? 'input:not([type="hidden"]):not([type="password"]), textarea, [role="searchbox"], [contenteditable="true"]'
      : INTERACTIVE_SELECTOR;
    const items = Array.from(document.querySelectorAll(querySelector));
    let bestEl = null;
    let bestScore = 0;

    for (const el of items) {
      if (!isVisible(el)) continue;
      if ((el.getAttribute('type') || '').toLowerCase() === 'password') continue;
      const hay = [
        el.getAttribute('aria-label') || '',
        el.getAttribute('placeholder') || '',
        el.getAttribute('title') || '',
        el.textContent || '',
        el.getAttribute('name') || '',
      ]
        .join(' ')
        .replace(/\s+/g, ' ');
      const score = matchScore(target, hay);
      if (score > bestScore) {
        bestScore = score;
        bestEl = el;
      }
    }
    return bestScore >= 30 ? bestEl : null;
  }

  /**
   * Click a resolved element safely (scrolling it into view first).
   * @param {{ ref?: string; target?: string; selector?: string }} msg
   */
  function domClick(msg) {
    const el = findElement(msg.ref, msg.target, msg.selector, false);
    if (!el) {
      return { ok: false, error: `Element matching '${msg.target || msg.ref || msg.selector}' not found on page.` };
    }
    if ((el.getAttribute('type') || '').toLowerCase() === 'password') {
      return { ok: false, error: 'Refused to interact with password field.' };
    }
    el.scrollIntoView({ block: 'center', inline: 'nearest', behavior: 'instant' });
    if (el instanceof HTMLElement) {
      el.focus({ preventScroll: true });
      el.click();
    } else {
      el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, view: window }));
    }
    return {
      ok: true,
      clicked: getLabel(el) || el.tagName.toLowerCase(),
      tag: el.tagName.toLowerCase(),
      url: location.href,
    };
  }

  /**
   * Type text into an input/textarea/contenteditable using framework-friendly events.
   * @param {{ ref?: string; target?: string; selector?: string; text: string; press_enter?: boolean; clear_first?: boolean }} msg
   */
  function domType(msg) {
    let el = findElement(msg.ref, msg.target, msg.selector, true);
    if (!el && msg.target && msg.target.toLowerCase().includes('search')) {
      el = document.querySelector(
        'input#search, input[name="search_query"], input[type="search"], input[role="combobox"], textarea[name="q"], input[name="q"]'
      );
    }
    if (!el) {
      return { ok: false, error: `Input matching '${msg.target || msg.ref || msg.selector}' not found on page.` };
    }
    if ((el.getAttribute('type') || '').toLowerCase() === 'password') {
      return { ok: false, error: 'Refused to type into a password field via DOM bridge.' };
    }
    el.scrollIntoView({ block: 'center', inline: 'nearest', behavior: 'instant' });
    if (el instanceof HTMLElement) el.focus({ preventScroll: true });

    const value = String(msg.text ?? '');
    if (el instanceof HTMLInputElement || el instanceof HTMLTextAreaElement) {
      const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
      const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
      const nextVal = msg.clear_first === false ? `${el.value}${value}` : value;
      if (setter) setter.call(el, nextVal);
      else el.value = nextVal;
      el.dispatchEvent(new Event('input', { bubbles: true }));
      el.dispatchEvent(new Event('change', { bubbles: true }));
    } else if (el instanceof HTMLElement && el.isContentEditable) {
      if (msg.clear_first !== false) el.textContent = '';
      el.textContent = `${el.textContent || ''}${value}`;
      el.dispatchEvent(new Event('input', { bubbles: true }));
    }

    if (msg.press_enter) {
      const enterOpts = { key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true, cancelable: true };
      el.dispatchEvent(new KeyboardEvent('keydown', enterOpts));
      el.dispatchEvent(new KeyboardEvent('keypress', enterOpts));
      el.dispatchEvent(new KeyboardEvent('keyup', enterOpts));
      const form = el.closest('form');
      if (form && typeof form.requestSubmit === 'function') {
        try {
          form.requestSubmit();
        } catch {}
      }
    }

    return {
      ok: true,
      typed_chars: value.length,
      target: getLabel(el) || el.tagName.toLowerCase(),
      pressed_enter: Boolean(msg.press_enter),
      url: location.href,
    };
  }

  chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    try {
      if (msg?.op === 'read_dom') {
        sendResponse({ ok: true, ...readDom(msg.max_elements) });
      } else if (msg?.op === 'dom_click') {
        sendResponse(domClick(msg));
      } else if (msg?.op === 'dom_type') {
        sendResponse(domType(msg));
      } else {
        sendResponse({ ok: false, error: `Unknown op: ${String(msg?.op)}` });
      }
    } catch (err) {
      sendResponse({ ok: false, error: err instanceof Error ? err.message : String(err) });
    }
    return false;
  });
})();
