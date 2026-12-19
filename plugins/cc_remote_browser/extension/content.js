(() => {
  if (window !== window.top || globalThis.ccRemoteBrowserContent) return;
  globalThis.ccRemoteBrowserContent = true;

  const CHANNEL = 'cc-remote-browser';
  const PAGE_SIZE = 120;
  // agy replaces the middle of tool results above 10 KiB with a preview.
  const READ_BUDGET = 8 * 1024;
  const encoder = new TextEncoder();
  const regionSelectors = {
    main: 'main,[role=main]',
    article: 'article,[role=article]',
    region: '[role=region],section[aria-label],section[aria-labelledby]',
    table: 'table,[role=table]',
    list: 'ul,ol,[role=list]',
    navigation: 'nav,[role=navigation]',
    form: 'form,[role=form]',
    dialog: 'dialog,[role=dialog]',
  };
  const controlRoles = ['link', 'button', 'textbox', 'searchbox', 'spinbutton', 'checkbox', 'radio', 'combobox'];
  const inputs = 'input:not([type=password]):not([type=file]):not([type=hidden])';
  const selector = 'a[href],button,' + inputs + ',textarea,select,'
    + controlRoles.map(role => '[role=' + role + ']').join(',');
  const privateControls = 'input[type=password],input[type=file],input[type=hidden]';
  const refs = new Map();
  const pageAddress = url => url.split('#', 1)[0];
  let owner;
  let handedBack = false;
  let handlingTool = false;
  let userClicked = false;
  let pendingNavigation;
  let navigationId = 0;
  let overlay;
  let cursor;

  function clear() {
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
    if (!owner || handedBack || !document.documentElement) return;
    if (!overlay?.isConnected) {
      overlay = document.createElement('div');
      overlay.setAttribute('data-cc-remote-browser', '');
      overlay.style.cssText = 'all:initial!important;position:fixed!important;inset:0!important;'
        + 'z-index:2147483647!important;pointer-events:none!important;';
      const shadow = overlay.attachShadow({ mode: 'closed' });
      const style = new CSSStyleSheet();
      style.replaceSync(
        'canvas{position:absolute;left:0;top:0;width:28px;height:28px;transition:transform 130ms ease-out}'
        + '@media(prefers-reduced-motion:reduce){canvas{transition:none}}'
      );
      shadow.adoptedStyleSheets = [style];
      cursor = pointer();
      shadow.append(cursor);
      document.documentElement.append(overlay);
    }
    const x = Math.min(Math.max(0, rect.left + rect.width / 2), Math.max(0, innerWidth - 26));
    const y = Math.min(Math.max(0, rect.top + rect.height / 2), Math.max(0, innerHeight - 26));
    cursor.style.transform = 'translate(' + x + 'px,' + y + 'px)';
  }

  function giveBack() {
    handedBack = true;
    owner = undefined;
    refs.clear();
    clear();
  }

  addEventListener('click', event => {
    if (event.isTrusted && owner) userClicked = true;
  }, { capture: true, passive: true });

  navigation.addEventListener('navigate', event => {
    if (!event.isTrusted || !owner || handedBack || handlingTool || event.downloadRequest != null) return;
    const from = pageAddress(location.href);
    if (pageAddress(event.destination.url) === from) return;
    // SPA link handlers may call pushState after the browser's click event.
    const userRouted = userClicked && navigator.userActivation.isActive;
    if (!event.userInitiated && !userRouted) return;
    userClicked = false;
    const attempt = { channel: CHANNEL, owner, from, id: ++navigationId };
    pendingNavigation = attempt;
    const report = action => { void chrome.runtime.sendMessage({ ...attempt, action }).catch(() => {}); };
    report('user-navigation');
    const cancel = () => {
      if (pendingNavigation === attempt) pendingNavigation = undefined;
      report('navigation-cancelled');
    };
    event.signal.addEventListener('abort', cancel, { once: true });
    queueMicrotask(() => {
      if (event.defaultPrevented && !event.signal.aborted) cancel();
    });
  });
  navigation.addEventListener('currententrychange', () => {
    if (pendingNavigation && pageAddress(location.href) !== pendingNavigation.from) giveBack();
  });

  async function syncOwner() {
    try {
      const reply = await chrome.runtime.sendMessage({ channel: CHANNEL, action: 'watch' });
      if (!reply?.owner) {
        if (owner) giveBack();
        return;
      }
      if (handedBack) return;
      owner = reply.owner;
    } catch {
      if (owner) giveBack();
    }
  }
  void syncOwner();
  addEventListener('pageshow', event => {
    if (event.persisted) void syncOwner();
  });
  document.addEventListener('visibilitychange', () => {
    if (owner && document.visibilityState === 'visible') void syncOwner();
  });

  function characterBoundary(text, index) {
    const after = text.charCodeAt(index);
    const before = text.charCodeAt(index - 1);
    return after >= 0xdc00 && after <= 0xdfff && before >= 0xd800 && before <= 0xdbff ? index - 1 : index;
  }

  function safeSlice(text, start, end) {
    return text.slice(start, characterBoundary(text, end)).replace(/[\uD800-\uDFFF]/gu, '\uFFFD');
  }

  function jsonBytes(value) {
    return encoder.encode(JSON.stringify(value)).length;
  }

  function readText(text, offset, budget) {
    const start = characterBoundary(text, Math.min(offset, text.length));
    let low = start;
    let high = Math.min(text.length, start + budget);
    while (low < high) {
      const middle = Math.ceil((low + high) / 2);
      if (jsonBytes(safeSlice(text, start, middle)) - 2 <= budget) low = middle;
      else high = middle - 1;
    }
    const end = characterBoundary(text, low);
    return { text: safeSlice(text, start, end), next: end < text.length ? end : null };
  }

  function ariaName(element) {
    const ids = element.getAttribute('aria-labelledby')?.trim();
    const referenced = ids?.split(/\s+/).map(id => document.getElementById(id)?.textContent).filter(Boolean).join(' ');
    return referenced || element.getAttribute('aria-label');
  }

  function label(element) {
    const name = ariaName(element) || element.labels?.[0]?.innerText
      || element.innerText || element.getAttribute('placeholder') || element.title || '';
    return safeSlice(name.trim(), 0, 160);
  }

  function visible(element) {
    return element.getClientRects().length > 0 && getComputedStyle(element).visibility === 'visible'
      && !element.closest('[inert],[aria-hidden=true]');
  }

  function nameMatches(name, query, match = 'contains') {
    if (!query) return true;
    const normalized = name.toLowerCase();
    if (match === 'exact') return normalized === query;
    if (match === 'prefix') return normalized.startsWith(query);
    return normalized.includes(query);
  }

  function scopeRoot(scope) {
    if (!scope) return { root: document.body ?? document.documentElement };
    const selector = Object.hasOwn(regionSelectors, scope.role) && regionSelectors[scope.role];
    if (!selector) throw new Error('Unsupported page region.');
    let index = scope.index ?? 0;
    const query = scope.name?.trim().toLowerCase();
    for (const root of document.querySelectorAll(selector)) {
      if (!visible(root)) continue;
      const heading = root.querySelector(':scope > :is(caption,legend,h1,h2,h3,h4,h5,h6)');
      const name = safeSlice((ariaName(root) || heading?.innerText || root.title || '').trim(), 0, 160);
      if (nameMatches(name, query) && index-- === 0) {
        return { root, region: { role: scope.role, name } };
      }
    }
    throw new Error('No visible region matches this scope. Try a different role, name, or index.');
  }

  function controlRole(element) {
    const explicit = element.getAttribute('role');
    if (controlRoles.includes(explicit)) return explicit;
    if (element.matches('a[href]')) return 'link';
    if (element.matches('button,input:is([type=submit],[type=button],[type=reset],[type=image])')) return 'button';
    if (element.matches('select,input[list]')) return 'combobox';
    if (element.matches('input[type=checkbox]')) return 'checkbox';
    if (element.matches('input[type=radio]')) return 'radio';
    if (element.matches('input[type=search]')) return 'searchbox';
    if (element.matches('input[type=number]')) return 'spinbutton';
    if (element.matches('textarea,input:is(:not([type]),[type=text],[type=email],[type=url],[type=tel])')) return 'textbox';
  }

  function linkUrl(element) {
    const link = element.closest('a[href]');
    if (!(link instanceof HTMLAnchorElement)) return undefined;
    try {
      const url = new URL(link.href);
      if (['https:', 'http:'].includes(url.protocol) && !url.username && !url.password && url.href.length <= 2048) {
        return url.href;
      }
    } catch {
      // A malformed href is still present as a control, with no URL in the result.
    }
  }

  function readControls(page, root, offset, budget, { role, query, match }) {
    refs.clear();
    const prefix = Array.from(crypto.getRandomValues(new Uint32Array(2)), n => n.toString(16)).join('-');
    const needle = query?.trim().toLowerCase();
    let skipped = 0;
    for (const element of root.querySelectorAll(selector)) {
      if (!visible(element) || element.matches(privateControls + ',:disabled,[aria-disabled=true]')) continue;
      const kind = controlRole(element);
      if (role && role !== kind) continue;
      const name = label(element);
      if (!nameMatches(name, needle, match)) continue;
      if (skipped < offset) {
        skipped++;
        continue;
      }
      const ref = prefix + '-' + (page.elements.length + 1);
      const entry = { ref, tag: safeSlice(element.localName, 0, 64), name, role: kind, href: linkUrl(element) };
      let cost = jsonBytes(entry) + Number(page.elements.length > 0);
      if (!page.elements.length && cost > budget && entry.href) {
        delete entry.href;
        cost = jsonBytes(entry);
      }
      if (cost > budget || page.elements.length === PAGE_SIZE) {
        if (!page.elements.length) throw new Error('The page address leaves too little room to return controls.');
        page.next_offset = offset + page.elements.length;
        break;
      }
      refs.set(ref, { element, name });
      page.elements.push(entry);
      budget -= cost;
    }
  }

  function snapshot(args) {
    let { offset, text_offset: textOffset } = args;
    if (offset === undefined && textOffset === undefined) {
      offset = 0;
      if (!args.role && !args.query) textOffset = 0;
    }
    for (const cursor of [offset, textOffset]) {
      if (cursor !== undefined && (!Number.isSafeInteger(cursor) || cursor < 0)) {
        throw new Error('Invalid page offset.');
      }
    }
    const { root, region } = scopeRoot(args.scope);
    const page = {
      url: location.href, title: safeSlice(document.title, 0, 160), text: '',
      elements: [], next_offset: null, next_text_offset: null,
    };
    if (region) page.scope = region;
    // Count the exact serialized bytes, leaving room for both continuation cursors.
    let budget = READ_BUDGET - jsonBytes({ ...page,
      next_offset: Number.MAX_SAFE_INTEGER, next_text_offset: Number.MAX_SAFE_INTEGER,
    });
    if (budget < 16) throw new Error('The page address is too long to read.');
    if (textOffset !== undefined) {
      const chunk = readText(root?.innerText ?? '', textOffset,
        offset === undefined ? budget : Math.floor(budget / 2));
      page.text = chunk.text;
      page.next_text_offset = chunk.next;
      budget -= jsonBytes(chunk.text) - 2;
    }
    if (offset !== undefined && root) readControls(page, root, offset, budget, args);
    return page;
  }

  function scrollPage({ scope, pixels }) {
    if (scope) {
      for (let node = scopeRoot(scope).root; node && node !== document.scrollingElement; node = node.parentElement) {
        if (node.scrollHeight <= node.clientHeight || !/^(auto|scroll|overlay)$/.test(getComputedStyle(node).overflowY)) {
          continue;
        }
        show(node.getBoundingClientRect());
        node.scrollBy({ top: pixels, behavior: 'instant' });
        return { status: 'scrolled', offset: node.scrollTop, url: location.href };
      }
    }
    show({ left: innerWidth / 2, top: innerHeight / 2, width: 0, height: 0 });
    scrollBy({ top: pixels, behavior: 'instant' });
    return { status: 'scrolled', offset: scrollY, url: location.href };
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
    if (link?.hasAttribute('download')) {
      throw new Error('This download needs you to take over.');
    }
    if (link && ((linkTarget && linkTarget !== '_self') || new URL(link.href).origin !== location.origin)) {
      return { navigateTo: link.href };
    }
    if ((formTarget && formTarget !== '_self')
        || (formAction && new URL(formAction, document.baseURI).origin !== location.origin)) {
      throw new Error('This form needs you to take over.');
    }
    element.click();
    return { status: 'applied' };
  }

  function fill(element, text) {
    const editable = element instanceof HTMLTextAreaElement
      || (element instanceof HTMLInputElement && ['text', 'search', 'email', 'url', 'tel', 'number'].includes(element.type));
    if (!editable || element.readOnly) throw new Error('This field needs you to take over.');
    if (element.value === text) return { status: 'applied', value: element.value };

    const previous = document.activeElement;
    const original = element.value;
    try {
      element.focus({ preventScroll: true });
      element.select();
      if (document.activeElement !== element || !element.isConnected
          || element.readOnly || element.matches(':disabled,[aria-disabled=true]') || element.value !== original) {
        throw new Error('The field changed while taking focus. Read the page again.');
      }
      // Chromium runs this edit in the task document and generates input and change events.
      document.execCommand(text ? 'insertText' : 'delete', false, text);
    } finally {
      if (document.activeElement === element) element.blur();
      if (document.activeElement === document.body && previous !== element && previous instanceof HTMLElement
          && previous !== document.body && previous.isConnected) {
        previous.focus({ preventScroll: true });
      }
    }
    if (!element.isConnected || element.value !== text) {
      throw new Error('The field did not retain the requested text. Read the page again before continuing.');
    }
    return { status: 'applied', value: element.value };
  }

  function run(message) {
    if (message.action === 'clear') {
      if (!owner || owner === message.owner) giveBack();
      return {};
    }
    if (pageAddress(message.url) !== pageAddress(location.href) || Date.now() > message.expires) {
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
    if (message.action === 'back') {
      if (history.length < 2) throw new Error('This task tab has no previous page.');
      history.back();
      return { status: 'navigating' };
    }
    if (message.action === 'read') return snapshot(message.args);
    if (message.action === 'scroll') return scrollPage(message.args);
    const element = target(message.args.ref);
    element.scrollIntoView({ block: 'nearest', inline: 'nearest', behavior: 'instant' });
    show(element.getBoundingClientRect());
    if (message.action === 'click') return click(element);
    if (message.action === 'fill') return fill(element, message.args.text);
    throw new Error('Unknown browser action.');
  }

  chrome.runtime.onMessage.addListener((message, sender, respond) => {
    if (sender.id !== chrome.runtime.id || message?.channel !== CHANNEL) return false;
    if (['click', 'fill', 'navigate', 'back'].includes(message.action)) userClicked = false;
    handlingTool = true;
    try {
      respond({ ok: true, result: run(message) });
    } catch (error) {
      respond({ ok: false, error: error.message, handedBack });
    } finally {
      handlingTool = false;
    }
    return false;
  });
})();
