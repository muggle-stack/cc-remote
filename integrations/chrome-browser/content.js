(() => {
  if (globalThis.ccRemoteBrowserContent) return;
  globalThis.ccRemoteBrowserContent = true;

  const CHANNEL = 'cc-remote-browser';
  const PAGE_SIZE = 120;
  const inputs = 'input:not([type=password]):not([type=file]):not([type=hidden])';
  const selector = 'a[href],button,' + inputs + ',textarea,[role=button],[role=link]';
  const refs = new Map();
  let owner;
  let handedBack = false;
  let overlay;
  let cursor;
  let timer;

  function clear() {
    clearTimeout(timer);
    overlay?.remove();
    overlay = cursor = undefined;
  }

  function pointer() {
    const canvas = document.createElement('canvas');
    canvas.width = canvas.height = 56;
    canvas.setAttribute('aria-hidden', 'true');
    const ctx = canvas.getContext('2d');
    if (!ctx) return canvas;
    ctx.scale(2, 2);
    ctx.beginPath();
    ctx.moveTo(5, 4);
    ctx.quadraticCurveTo(3.5, 3, 4, 5.4);
    ctx.lineTo(8.1, 20.8);
    ctx.quadraticCurveTo(8.5, 22.8, 9.8, 21);
    ctx.lineTo(13.8, 16);
    ctx.lineTo(20.1, 14.8);
    ctx.quadraticCurveTo(22.2, 14.3, 20.3, 13);
    ctx.closePath();
    ctx.strokeStyle = '#f1edff';
    ctx.lineWidth = 1.6;
    ctx.lineJoin = 'round';
    ctx.shadowColor = '#9680ff';
    ctx.shadowBlur = 9;
    ctx.stroke();
    return canvas;
  }

  function show(rect) {
    if (!overlay) {
      overlay = document.createElement('div');
      overlay.setAttribute('data-cc-remote-browser', '');
      overlay.style.cssText = 'all:initial!important;position:fixed!important;inset:0!important;'
        + 'z-index:2147483647!important;pointer-events:none!important;';
      const shadow = overlay.attachShadow({ mode: 'closed' });
      const style = new CSSStyleSheet();
      style.replaceSync(
        'span{position:absolute;top:12px;left:12px;width:32px;height:30px;display:grid;place-items:center;'
        + 'box-sizing:border-box;border:1px solid #ada5ff99;border-radius:9px;background:#272448;'
        + 'box-shadow:0 0 13px #8672f766}'
        + 'i{width:13px;height:10px;border:1.5px solid #dfd8ff;border-radius:2px;position:relative}'
        + 'i::before{content:"";position:absolute;top:-3px;right:-3px;width:5px;height:5px;'
        + 'border-radius:50%;background:#bcafff;box-shadow:0 0 0 2px #272448,0 0 7px #bdabff}'
        + 'i::after{content:"";position:absolute;bottom:-4px;left:3px;width:7px;border-bottom:1.5px solid #dfd8ff}'
        + 'canvas{position:absolute;left:0;top:0;width:28px;height:28px;transition:transform 130ms ease-out}'
        + '@media(prefers-reduced-motion:reduce){canvas{transition:none}}'
      );
      shadow.adoptedStyleSheets = [style];
      const badge = document.createElement('span');
      badge.setAttribute('role', 'img');
      badge.setAttribute('aria-label', 'Agent 正在使用此页面');
      badge.append(document.createElement('i'));
      cursor = pointer();
      cursor.style.visibility = 'hidden';
      shadow.append(badge, cursor);
      document.documentElement.append(overlay);
    }
    if (rect) {
      const x = Math.min(Math.max(0, rect.left + rect.width / 2), Math.max(0, innerWidth - 26));
      const y = Math.min(Math.max(0, rect.top + rect.height / 2), Math.max(0, innerHeight - 26));
      cursor.style.transform = 'translate(' + x + 'px,' + y + 'px)';
      cursor.style.visibility = 'visible';
    }
    clearTimeout(timer);
    timer = setTimeout(clear, 35_000);
  }

  function giveBack() {
    handedBack = true;
    owner = undefined;
    refs.clear();
    clear();
  }

  function notifyTakeover(previousOwner) {
    return chrome.runtime.sendMessage({ channel: CHANNEL, action: 'takeover', owner: previousOwner }).catch(() => {});
  }

  function handBack(event) {
    if (!event.isTrusted || handedBack) return;
    const previousOwner = owner;
    // Preserve input that arrived before the worker bound the task tab.
    giveBack();
    if (previousOwner) void notifyTakeover(previousOwner);
  }
  for (const event of ['pointerdown', 'keydown', 'wheel']) {
    addEventListener(event, handBack, { capture: true, passive: true });
  }
  addEventListener('blur', event => {
    // The parent can detect focus entering a child even if its origin is unapproved.
    if (document.hasFocus() && document.activeElement?.matches('iframe,frame')) handBack(event);
  });
  void chrome.runtime.sendMessage({ channel: CHANNEL, action: 'watch' }).then(reply => {
    if (!reply?.owner) return;
    if (handedBack) return notifyTakeover(reply.owner);
    owner = reply.owner;
  }).catch(() => {});
  // Embedded documents report takeover only. Page operations run in the top frame.
  if (window !== window.top) return;

  function label(element) {
    return (element.getAttribute('aria-label') || element.labels?.[0]?.innerText
      || element.innerText || element.getAttribute('placeholder') || element.title || '').trim().slice(0, 160);
  }

  function visible(element) {
    return element.getClientRects().length > 0 && getComputedStyle(element).visibility === 'visible'
      && !element.closest('[inert],[aria-hidden=true]');
  }

  function snapshot(offset) {
    if (!Number.isSafeInteger(offset) || offset < 0) throw new Error('Invalid control offset.');
    refs.clear();
    const prefix = Array.from(crypto.getRandomValues(new Uint32Array(2)), n => n.toString(16)).join('-');
    const elements = [];
    let skipped = 0;
    let nextOffset = null;
    for (const element of document.querySelectorAll(selector)) {
      if (!visible(element) || element.matches(':disabled,[aria-disabled=true]')) continue;
      if (skipped < offset) {
        skipped++;
        continue;
      }
      if (elements.length === PAGE_SIZE) {
        nextOffset = offset + elements.length;
        break;
      }
      const name = label(element);
      const ref = prefix + '-' + (elements.length + 1);
      refs.set(ref, { element, name });
      elements.push({ ref, tag: element.localName, name });
    }
    return {
      url: location.href, title: document.title, text: (document.body?.innerText ?? '').slice(0, 12000),
      elements, next_offset: nextOffset,
    };
  }

  function target(ref) {
    const entry = refs.get(ref);
    if (!entry?.element.isConnected || !visible(entry.element) || entry.name !== label(entry.element)
        || entry.element.matches(':disabled,[aria-disabled=true]')) {
      throw new Error('The element changed. Read the page again.');
    }
    return entry.element;
  }

  function click(element) {
    if (!(element instanceof HTMLElement) || element.matches('input[type=file],input[type=password]')) {
      throw new Error('This control needs you to take over.');
    }
    const link = element.closest('a[href]');
    const defaultTarget = document.querySelector('base[target]')?.target;
    const formTarget = element.getAttribute('formtarget') || (element.form && (element.form.target || defaultTarget));
    const formAction = element.form && (element.getAttribute('formaction') || element.form.action);
    const linkTarget = link?.target || defaultTarget;
    if (link && (link.hasAttribute('download') || (linkTarget && linkTarget !== '_self')
                 || new URL(link.href).origin !== location.origin)) {
      throw new Error('Open links to approved websites with browser_navigate.');
    }
    if ((formTarget && formTarget !== '_self')
        || (formAction && new URL(formAction, document.baseURI).origin !== location.origin)) {
      throw new Error('This form needs you to take over.');
    }
    element.click();
  }

  function fill(element, text) {
    const editable = element instanceof HTMLTextAreaElement
      || (element instanceof HTMLInputElement && ['text', 'search', 'email', 'url', 'tel', 'number'].includes(element.type));
    if (!editable || element.readOnly) throw new Error('This field needs you to take over.');
    const prototype = element instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(prototype, 'value').set.call(element, text);
    element.dispatchEvent(new Event('input', { bubbles: true }));
    element.dispatchEvent(new Event('change', { bubbles: true }));
  }

  function run(message) {
    if (message.action === 'clear') {
      if (!owner || owner === message.owner) giveBack();
      return {};
    }
    if (message.origin !== location.origin || Date.now() > message.expires) {
      throw new Error('The page changed or the action expired.');
    }
    if (handedBack || (owner && owner !== message.owner)) {
      throw new Error('This page has been handed back to the user.');
    }
    owner = message.owner;
    if (message.action === 'navigate') {
      location.assign(message.args.url);
      return { status: 'navigating', url: message.args.url };
    }
    if (message.action === 'read') {
      const page = snapshot(message.args.offset ?? 0);
      show();
      return page;
    }
    if (message.action === 'scroll') {
      show({ left: innerWidth / 2, top: innerHeight / 2, width: 0, height: 0 });
      scrollBy({ top: message.args.pixels, behavior: 'instant' });
      return { status: 'scrolled', offset: scrollY };
    }
    const element = target(message.args.ref);
    element.scrollIntoView({ block: 'nearest', inline: 'nearest', behavior: 'instant' });
    show(element.getBoundingClientRect());
    if (message.action === 'click') click(element);
    else if (message.action === 'fill') fill(element, message.args.text);
    else throw new Error('Unknown browser action.');
    return { status: 'applied' };
  }

  chrome.runtime.onMessage.addListener((message, sender, respond) => {
    if (sender.id !== chrome.runtime.id || message?.channel !== CHANNEL) return false;
    try {
      respond({ ok: true, result: run(message) });
    } catch (error) {
      respond({ ok: false, error: error.message, handedBack });
    }
    return false;
  });
})();
