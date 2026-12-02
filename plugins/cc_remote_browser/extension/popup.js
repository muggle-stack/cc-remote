const CHANNEL = 'cc-remote-browser';
const $ = id => document.getElementById(id);

async function origins() {
  const { allowedOrigins = [] } = await chrome.storage.local.get('allowedOrigins');
  return allowedOrigins;
}

async function refreshSites() {
  const allSites = await allSitesGranted();
  $('access-mode').textContent = allSites ? '所有网站' : '指定站点';
  $('access-label').textContent = $('access-mode').textContent;
  $('toggle-all').textContent = allSites ? '改为按站点' : '允许所有网站';
  $('toggle-all').dataset.enabled = String(allSites);
  $('site-settings').hidden = allSites;
  $('sites').replaceChildren();
  if (allSites) return;
  for (const origin of await origins()) {
    const row = document.createElement('li');
    row.className = 'line';
    row.append(origin);
    const revoke = document.createElement('button');
    revoke.className = 'quiet';
    revoke.textContent = '撤销';
    revoke.addEventListener('click', async () => {
      const allowedOrigins = (await origins()).filter(value => value !== origin);
      const currentPattern = sitePattern(new URL(origin));
      await chrome.storage.local.set({ allowedOrigins });
      if (!allowedOrigins.some(value => sitePattern(new URL(value)) === currentPattern)) {
        await chrome.permissions.remove({ origins: [currentPattern] });
      }
      await refreshSites();
    });
    row.append(revoke);
    $('sites').append(row);
  }
}

async function status(action = 'status') {
  const { connection } = await chrome.runtime.sendMessage({ channel: CHANNEL, action });
  $('connection-action').textContent = connection === 'disconnected' ? '连接' : '断开连接';
  $('connect').dataset.connected = String(connection !== 'disconnected');
  $('status').dataset.state = connection;
  $('status').textContent = { connected: '已连接', connecting: '连接中', disconnected: '未连接' }[connection];
  if (action === 'connect' && connection === 'disconnected') {
    $('message').textContent = '本机消息桥未连接。请检查 cc-remote Browser 是否已安装。';
  }
}

$('open-sites').addEventListener('click', () => {
  $('overview').hidden = true;
  $('site-view').hidden = false;
  $('message').textContent = '';
  $('back').focus();
});
$('back').addEventListener('click', () => {
  $('site-view').hidden = true;
  $('overview').hidden = false;
  $('message').textContent = '';
  $('open-sites').focus();
});
$('connect').addEventListener('click', () => {
  void status($('connect').dataset.connected === 'true' ? 'disconnect' : 'connect');
});
$('toggle-all').addEventListener('click', async () => {
  const allow = $('toggle-all').dataset.enabled !== 'true';
  try {
    const changed = allow
      ? await chrome.permissions.request({ origins: ALL_SITE_PATTERNS })
      : await chrome.permissions.remove({ origins: ALL_SITE_PATTERNS });
    if (!changed) throw new Error(allow ? '未允许所有网站。' : '请在 Chrome 的扩展设置里更改网站权限。');
    $('message').textContent = '';
    await refreshSites();
  } catch (error) {
    $('message').textContent = error.message;
  }
});
$('grant').addEventListener('submit', async event => {
  event.preventDefault();
  try {
    const url = new URL($('site').value);
    if (!['https:', 'http:'].includes(url.protocol) || url.username || url.password) {
      throw new Error('请输入 HTTP 或 HTTPS 站点。');
    }
    const allowed = await chrome.permissions.request({ origins: [sitePattern(url)] });
    if (!allowed) throw new Error('站点未获授权。');
    await chrome.storage.local.set({ allowedOrigins: [...new Set([...await origins(), url.origin])] });
    $('site').value = '';
    $('message').textContent = '已授权 ' + url.origin;
    await refreshSites();
  } catch (error) {
    $('message').textContent = error.message;
  }
});
void refreshSites();
void status();
setInterval(() => { void status().catch(() => {}); }, 1000);
