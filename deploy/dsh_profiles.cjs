// Run with the Web Host's own Node and YAML parser. Profile contents travel
// through anonymous pipes only. Never log a native parse error or load a plugin.
'use strict';
const { createRequire } = require('node:module');
const { readFileSync } = require('node:fs');
const { isDeepStrictEqual } = require('node:util');

function prepare({ cli, version, desktop, web, common, plugins, sockets, probe }) {
  const [major, minor, patch] = process.versions.node.split('.').map(Number);
  if (!(major === 24 && (minor > 22 || minor === 22 && patch >= 3) ||
        major === 26 && (minor > 13 || minor === 13 && patch >= 1) || major > 26))
    throw Error();
  const dsh = createRequire(cli);
  for (const pkg of ['dsh', 'dsh-agent', 'dsh-web-app', 'dsh-llm', 'dsh-tools']) {
    if (dsh('@deepseek-ai/' + pkg + '/package.json').version !== version) throw Error();
  }
  const yaml = createRequire(dsh.resolve('@deepseek-ai/dsh-app-boot'))('yaml');
  if (probe) return { version };
  process.exitCode = 3;
  function parse(text) {
    const doc = yaml.parseDocument(text, {
      customTags: [{ tag: 'tag:yaml.org,2002:js', resolve: value => value }],
    });
    if (doc.errors.length || doc.warnings.length ||
        (doc.contents !== null && !yaml.isSeq(doc.contents))) throw Error();
    return doc;
  }
  function rows(doc) {
    return doc.toJS({ maxAliasCount: 32 }) || [];
  }
  // This overlay comes last. Leave the operator's Web overlays (including
  // immutable release files), profile settings and their relative paths intact.
  function additions(layers, entry, allowExisting = false) {
    const matches = [];
    function scan(items) {
      for (const item of items) {
        if (item.insert) scan(item.insert);
        if (item.group && Array.isArray(item.config)) scan(item.config);
        if (['cc-remote-metadata', 'cc-remote-web-handoff', 'cc-remote-desktop'].includes(item.id) ||
            /\/(?:cc-remote(?:-metadata)?|desktop-shared|web-handoff)\.mjs$/.test(item.name))
          matches.push(item);
      }
    }
    for (const layer of layers) scan(layer);
    if (allowExisting && matches.some(item => isDeepStrictEqual(item, entry))) {
      if (matches.some(item => item.id !== 'cc-remote-metadata' && !isDeepStrictEqual(item, entry)) ||
          matches.filter(item => item.id === entry.id).length !== 1) throw Error();
      return [];
    }
    if (matches.length > 1 || matches.some(item => item.id !== 'cc-remote-metadata' || !item.name))
      throw Error();
    const result = matches.length ? [{ id: 'cc-remote-metadata', disabled: true }] : [];
    result.push({ insert: [entry] });
    return result;
  }
  const shared = rows(parse(common));
  // A home-wide change could re-enable metadata *after* the Desktop layer.
  if (shared.some(row => row.id?.startsWith('cc-remote-') ||
      row.insert?.some(item => item.id?.startsWith('cc-remote-')))) throw Error();
  const overlay = additions([...web.map(layer => rows(parse(layer))), shared], {
    id: 'cc-remote-web-handoff', name: plugins + '/web-handoff.mjs', config: { socket: sockets.handoff_socket },
  });
  let updated = desktop;
  if (desktop !== null) {
    const doc = parse(desktop);
    const original = rows(doc);
    const extra = additions([original], {
      id: 'cc-remote-desktop', name: plugins + '/desktop-shared.mjs', config: { socket: sockets.socket },
    }, true);
    if (extra.length) {
      if (doc.contents?.flow) {
        for (const item of extra) doc.add(item);
        updated = doc.toString();
      } else {
        updated = desktop + (desktop && !desktop.endsWith('\n') ? '\n' : '') + yaml.stringify(extra);
      }
      if (!isDeepStrictEqual(rows(parse(updated)), [...original, ...extra])) throw Error();
    }
  }
  return { desktop: updated, web: yaml.stringify(overlay) };
}

try {
  process.exitCode = 2;
  const result = prepare(JSON.parse(readFileSync(0, 'utf8')));
  process.stdout.write(JSON.stringify(result));
  process.exitCode = 0;
} catch {
  // The parent renders the exit category. YAML diagnostics can contain secrets.
}
