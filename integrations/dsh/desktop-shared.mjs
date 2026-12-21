/** Optional DSH Desktop profile plugin. Never export the Electron IPC secret.
 * Only the local Wrapper can ask for the standard Web API login. No login URL
 * is printed or persisted, and the socket dies with this Host. */
import { chmodSync, lstatSync, unlinkSync } from 'node:fs';
import { connect, createServer } from 'node:net';
import { dirname, isAbsolute } from 'node:path';
import * as metadata from './cc-remote.mjs';

export const name = 'cc-remote-desktop';
export const inject = [...metadata.inject, 'webServer'];

function privatePath(path) {
  if (typeof path !== 'string' || !isAbsolute(path) || Buffer.byteLength(path) > 103) return false;
  const dir = lstatSync(dirname(path));
  return dir.isDirectory() && dir.uid === process.getuid() && !(dir.mode & 0o077);
}

// Never unlink a live listener, even during two near-simultaneous startups.
async function removeStale(path) {
  const old = lstatSync(path, { throwIfNoEntry: false });
  if (!old) return;
  if (!old.isSocket() || old.uid !== process.getuid()) throw new Error();
  const refused = await new Promise(resolve => {
    const probe = connect(path);
    probe.once('connect', () => { probe.destroy(); resolve(false); });
    probe.once('error', error => resolve(error.code === 'ECONNREFUSED'));
    probe.setTimeout(1000, () => { probe.destroy(); resolve(false); });
  });
  const current = lstatSync(path);
  if (!refused || old.dev !== current.dev || old.ino !== current.ino) throw new Error();
  unlinkSync(path);
}

function login(ctx) {
  const origin = ctx.webServer.getOrigin();
  if (!/^http:\/\/127\.0\.0\.1:\d+$/u.test(origin)) throw new Error();
  const entries = [];
  ctx.emit(ctx.webServer, 'webserver/entry-url', origin + '/', entries);
  const entry = entries.find(e => e.label === 'dsh web');
  const url = new URL(entry.url);
  const token = url.searchParams.get('token');
  if (url.origin !== origin || url.pathname !== '/' || url.username || url.password || url.hash
    || url.search !== '?token=' + token || !/^[A-Za-z0-9_-]{43}$/u.test(token)) throw new Error();
  return JSON.stringify({ schema: 1, origin, token });
}

export function apply(ctx, config) {
  serve(ctx, config);
}

export function serve(ctx, config, control) {
  metadata.apply(ctx);
  const path = config?.socket;
  let closed = false;
  const unavailable = () => console.warn('cc-remote: Desktop sharing unavailable. Check the private socket and local Web API.');
  const server = createServer(socket => {
    socket.on('error', () => socket.destroy());
    socket.setTimeout(2000, () => socket.destroy());
    try {
      if (closed || !privatePath(path)) return socket.destroy();
      const record = login(ctx) + '\n';
      if (!control) return socket.end(record);
      socket.write(record);
      // The optional Web owner accepts one bounded request on this same
      // private channel. No owner actions are exposed through browser HTTP.
      let line = '';
      socket.setEncoding('utf8');
      socket.on('data', chunk => {
        line += chunk;
        if (line.length > 16384) return socket.destroy();
        if (!line.includes('\n')) return;
        socket.pause();
        socket.setTimeout(15000);
        void Promise.resolve().then(() => control(JSON.parse(line)))
          .then(reply => socket.end(JSON.stringify(reply) + '\n'))
          .catch(() => socket.end('{"status":"failed"}\n'));
      });
    } catch { socket.destroy(); }
  });
  server.on('error', unavailable);
  ctx.effect(() => () => {
    closed = true;
    server.close();
  }, 'cc-remote: Desktop pairing');
  // A sharing setup failure must not prevent the desktop application starting.
  void Promise.resolve(ctx.get('loader')?.await()).then(async () => {
    if (closed) return;
    if (!privatePath(path)) throw new Error();
    await removeStale(path);
    if (closed) return;
    login(ctx);
    server.listen(path, () => {
      try { chmodSync(path, 0o600); }
      catch { server.close(); unavailable(); }
    });
  }).catch(unavailable);
}
