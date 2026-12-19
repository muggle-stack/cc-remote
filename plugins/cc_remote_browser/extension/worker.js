importScripts('site-access.js');

const HOST = 'com.cc_remote.browser';
const CHANNEL = 'cc-remote-browser';
const PAGE_MONITOR = 'cc-remote-browser-page';
const TOOL_PREFIX = 'browser_';
const OWNERSHIP_TIMEOUT = 10 * 60_000;
const SITE_ACCESS_ERROR = 'Allow all websites or approve this site in the cc-remote Browser extension.';
const HANDED_BACK = 'The user took over by navigating the task tab. Pause browser actions and ask before continuing. A new task tab can be opened after the user closes this one.';
const pages = new Map();
let host;
let connection = 'disconnected';
let inFlight = false;

function validUrl(value) {
  if (typeof value !== 'string' || value.length > 2048) throw new Error('Invalid browser URL.');
  const url = new URL(value);
  if (!['https:', 'http:'].includes(url.protocol) || url.username || url.password) {
    throw new Error('Use an HTTP or HTTPS page URL.');
  }
  return url;
}

async function approvedUrl(value) {
  const url = validUrl(value);
  const { allowedOrigins = [] } = await chrome.storage.local.get('allowedOrigins');
  if ((!allowedOrigins.includes(url.origin) && !await allSitesGranted())
      || !await chrome.permissions.contains({ origins: [sitePattern(url)] })) {
    throw new Error(SITE_ACCESS_ERROR);
  }
  return url;
}

async function grantedSitePatterns() {
  if (await allSitesGranted()) return ALL_SITE_PATTERNS;
  const { allowedOrigins = [] } = await chrome.storage.local.get('allowedOrigins');
  const matches = [...new Set(allowedOrigins.map(origin => sitePattern(validUrl(origin))))];
  return (await Promise.all(matches.map(async match =>
    await chrome.permissions.contains({ origins: [match] }) ? match : null
  ))).filter(Boolean);
}

async function registerPageMonitor() {
  const granted = await grantedSitePatterns();
  if (!granted.length) throw new Error(SITE_ACCESS_ERROR);
  const monitor = {
    id: PAGE_MONITOR, matches: granted, js: ['content.js'], allFrames: true,
    runAt: 'document_start', persistAcrossSessions: false,
  };
  const chromium = navigator.userAgentData?.brands.find(({ brand }) => brand === 'Chromium');
  // Dynamic registration gained support for related frames in Chrome 119.
  if (Number(chromium?.version) >= 119) monitor.matchOriginAsFallback = true;
  const [existing] = await chrome.scripting.getRegisteredContentScripts({ ids: [monitor.id] });
  if (!existing) {
    // Chrome must install the monitor before navigating to a task document.
    await chrome.scripting.registerContentScripts([monitor]);
  } else if (!existing.allFrames || (monitor.matchOriginAsFallback && !existing.matchOriginAsFallback)
             || existing.matches.length !== granted.length || !granted.every(match => existing.matches.includes(match))) {
    await chrome.scripting.updateContentScripts([monitor]);
  }
}

function ensureCurrent(request, port, slot) {
  if (port !== host || Date.now() > request.expires) {
    throw new Error('Chrome operation expired.');
  }
  if (slot && (slot.handedBack || pages.get(request.owner) !== slot)) {
    throw new Error(HANDED_BACK);
  }
}

function clearOverlay(slot) {
  return chrome.tabs.sendMessage(slot.tabId, { channel: CHANNEL, action: 'clear', owner: slot.owner },
    { frameId: 0 }).catch(() => {});
}

function release(slot) {
  if (pages.get(slot.owner) === slot) pages.delete(slot.owner);
  return clearOverlay(slot);
}

function handBack(slot) {
  if (pages.get(slot.owner) !== slot || slot.handedBack) return;
  slot.handedBack = true;
  return clearOverlay(slot);
}

function confirmUserNavigation(slot, url) {
  if (slot.userNavigation && url && url.split('#', 1)[0] !== slot.userNavigation.from) {
    void handBack(slot);
  }
}

function disconnected(port) {
  if (host !== port) return;
  connection = 'disconnected';
  host = undefined;
  for (const slot of pages.values()) void release(slot);
}

function connect() {
  if (host) return;
  connection = 'connecting';
  let port;
  try {
    port = chrome.runtime.connectNative(HOST);
  } catch {
    connection = 'disconnected';
    return;
  }
  host = port;
  port.onDisconnect.addListener(() => {
    void chrome.runtime.lastError;
    disconnected(port);
  });
  port.onMessage.addListener(message => {
    if (port !== host) return;
    if (message.connected === true) {
      connection = 'connected';
      return;
    }
    if (connection === 'connected') void deliver(message, port);
  });
}

async function deliver(message, port) {
  if (!message || typeof message.id !== 'string') return;
  if (inFlight) {
    port.postMessage({ id: message.id, error: 'Chrome is finishing another operation.' });
    return;
  }
  inFlight = true;
  let reply;
  try {
    reply = { result: await handle(message, port) };
  } catch (error) {
    reply = { error: error.message };
  } finally {
    inFlight = false;
  }
  if (port === host) port.postMessage({ id: message.id, ...reply });
}

async function handle(request, port) {
  ensureCurrent(request, port);
  for (const slot of pages.values()) {
    if (!slot.handedBack && Date.now() - slot.used > OWNERSHIP_TIMEOUT) void release(slot);
  }
  const wireAction = request.tool.slice(TOOL_PREFIX.length);
  const requestedAction = wireAction === 'read_scoped' ? 'read'
    : wireAction === 'scroll_scoped' ? 'scroll' : wireAction;
  const slot = pages.get(request.owner);
  if (slot?.handedBack) throw new Error(HANDED_BACK);
  if (requestedAction === 'open' && !slot) {
    if (request.args.reuse_existing_tab) {
      throw new Error('The task tab was lost or closed. Stop browsing and report it to the user.');
    }
    if (pages.size >= 12) throw new Error('Too many task pages are open.');
    const url = await approvedUrl(request.args.url);
    await registerPageMonitor();
    const window = await chrome.windows.getLastFocused({ windowTypes: ['normal'] });
    if (window?.id === undefined || window.type !== 'normal') throw new Error('Open a normal Chrome window first.');
    ensureCurrent(request, port);
    // Never create a window or select the new tab.
    const tab = await chrome.tabs.create({ windowId: window.id, url: 'about:blank', active: false });
    const newSlot = { owner: request.owner, tabId: tab.id, used: Date.now(), handedBack: false };
    ensureCurrent(request, port);
    pages.set(request.owner, newSlot);
    try {
      await chrome.tabs.update(newSlot.tabId, { url: url.href });
    } catch (error) {
      await release(newSlot);
      throw error;
    }
    return { url: url.href, status: 'opened' };
  }
  if (!slot) {
    throw new Error('No task tab belongs to this session. If it previously opened one, stop and ask the user before opening another.');
  }
  const action = requestedAction === 'open' ? 'navigate' : requestedAction;
  if (action === 'release') {
    await release(slot);
    return { status: 'released' };
  }

  const tab = await chrome.tabs.get(slot.tabId).catch(() => null);
  confirmUserNavigation(slot, tab?.url);
  ensureCurrent(request, port, slot);
  if (!tab || tab.discarded || !tab.url) {
    throw new Error('The task page is closed, suspended, or loading an unapproved site.');
  }
  const current = await approvedUrl(tab.url);
  ensureCurrent(request, port, slot);
  slot.used = Date.now();

  if (!['read', 'click', 'fill', 'scroll', 'navigate', 'back'].includes(action)) throw new Error('Unknown browser action.');
  if (tab.status === 'loading' || tab.pendingUrl) {
    throw new Error('The task page is still loading. Read it again when ready.');
  }
  let args = request.args;
  if (action === 'navigate') {
    const target = await approvedUrl(args.url);
    ensureCurrent(request, port, slot);
    if (requestedAction === 'open' && target.href === current.href) {
      return { url: current.href, status: 'opened' };
    }
    await registerPageMonitor();
    args = { url: target.href };
  }
  ensureCurrent(request, port, slot);
  const [document] = await chrome.scripting.executeScript({
    target: { tabId: slot.tabId, frameIds: [0] },
    func: () => globalThis.ccRemoteBrowserContent === true,
  });
  ensureCurrent(request, port, slot);
  if (!document?.documentId || document.result !== true) {
    throw new Error('This document lacks a takeover monitor. Release it and open a new task page.');
  }
  const run = (action, args) => {
    ensureCurrent(request, port, slot);
    return chrome.tabs.sendMessage(slot.tabId, {
      channel: CHANNEL, action, owner: slot.owner, url: current.href,
      args, expires: request.expires,
    }, { documentId: document.documentId });
  };
  let response = await run(action, args);
  if (action === 'click' && response?.ok && response.result?.navigateTo) {
    const target = await approvedUrl(response.result.navigateTo);
    await registerPageMonitor();
    response = await run('navigate', { url: target.href });
  }
  if (response?.handedBack) {
    await handBack(slot);
    throw new Error(HANDED_BACK);
  }
  if (!response?.ok) throw new Error(response?.error ?? 'The page did not confirm the operation.');
  return response.result;
}

chrome.tabs.onRemoved.addListener(tabId => {
  for (const slot of pages.values()) if (slot.tabId === tabId) pages.delete(slot.owner);
});
chrome.tabs.onUpdated.addListener((tabId, change, tab) => {
  if (!change.url && change.status !== 'complete') return;
  const slot = [...pages.values()].find(page => page.tabId === tabId);
  if (!slot?.userNavigation) return;
  if (!tab.url) void handBack(slot); // The new document can be outside the extension's grants.
  else confirmUserNavigation(slot, tab.url);
  if (change.status === 'complete') slot.userNavigation = undefined;
});
async function reconnectIfEnabled() {
  if ((await chrome.storage.local.get('enabled')).enabled) connect();
}

chrome.runtime.onStartup.addListener(reconnectIfEnabled);
chrome.runtime.onInstalled.addListener(reconnectIfEnabled);
chrome.runtime.onMessage.addListener((message, sender, respond) => {
  if (message?.channel !== CHANNEL || sender.id !== chrome.runtime.id) return false;
  if (message.action === 'watch') {
    const slot = [...pages.values()].find(page => page.tabId === sender.tab?.id);
    if (slot) confirmUserNavigation(slot, sender.url);
    respond({ owner: slot?.handedBack ? undefined : slot?.owner });
    return false;
  }
  if (message.action === 'user-navigation' || message.action === 'navigation-cancelled') {
    const slot = pages.get(message.owner);
    if (!slot || slot.handedBack || sender.frameId !== 0 || sender.tab?.id !== slot.tabId) return false;
    if (message.action === 'user-navigation') {
      const attempt = { from: message.from, document: sender.documentId, id: message.id };
      slot.userNavigation = attempt;
      // A same-document navigation can commit before this message reaches the worker.
      void chrome.tabs.get(slot.tabId).then(tab => {
        if (slot.userNavigation === attempt) confirmUserNavigation(slot, tab.url);
      }).catch(() => {});
    } else if (slot.userNavigation?.document === sender.documentId && slot.userNavigation?.id === message.id) {
      slot.userNavigation = undefined;
    }
    return false;
  }
  if (sender.url !== chrome.runtime.getURL('popup.html')) return false;

  if (message.action === 'connect') {
    void chrome.storage.local.set({ enabled: true });
    connect();
  } else if (message.action === 'disconnect') {
    void chrome.storage.local.set({ enabled: false });
    if (host) {
      const port = host;
      disconnected(port);
      port.disconnect();
    }
  }
  respond({ connection });
  return false;
});
