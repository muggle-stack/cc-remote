const CHANNEL = 'cc-remote-browser';
const $ = id => document.getElementById(id);
const pattern = url => url.protocol + '//' + url.hostname + '/*';

async function origins() {
  const { allowedOrigins = [] } = await chrome.storage.local.get('allowedOrigins');
  return allowedOrigins;
}

async function refreshSites() {
  $('sites').replaceChildren();
  for (const origin of await origins()) {
    const row = document.createElement('li');
    row.append(origin);
    const revoke = document.createElement('button');
    revoke.textContent = '撤销';
    revoke.addEventListener('click', async () => {
      const allowedOrigins = (await origins()).filter(value => value !== origin);
      const currentPattern = pattern(new URL(origin));
      await chrome.storage.local.set({ allowedOrigins });
      if (!allowedOrigins.some(value => pattern(new URL(value)) === currentPattern)) {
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
  $('connect').textContent = connection === 'disconnected' ? '连接' : '断开';
  $('connect').dataset.connected = String(connection !== 'disconnected');
  $('status').textContent = { connected: '已连接本机 MCP', connecting: '正在连接…',
    disconnected: '未连接。先注册本机消息桥，再点击连接。' }[connection];
}

$('connect').addEventListener('click', () => {
  void status($('connect').dataset.connected === 'true' ? 'disconnect' : 'connect');
});
$('grant').addEventListener('submit', async event => {
  event.preventDefault();
  try {
    const url = new URL($('site').value);
    if (!['https:', 'http:'].includes(url.protocol) || url.username || url.password) {
      throw new Error('请输入 HTTP 或 HTTPS 站点。');
    }
    const allowed = await chrome.permissions.request({ origins: [pattern(url)] });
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
