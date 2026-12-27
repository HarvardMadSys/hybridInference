import { readFile } from 'node:fs/promises';
import { join, posix } from 'node:path';
import { fileURLToPath } from 'node:url';
import { gzipSync } from 'node:zlib';

const build = fileURLToPath(new URL('../../apps/frontend/.next/', import.meta.url));
const javascript = (file) => file.endsWith('.js');

// Keep route groups when finding layouts, then use the public URL Next emitted.
// A handler can also have a client entry but has no interactive page to load.
function initialFiles(paths, pages) {
  const routes = new Map();
  for (const [entry, url] of Object.entries(paths)) {
    if (!entry.endsWith('/page') || entry === '/_not-found/page') continue;
    if (!entry.startsWith('/') || !pages[entry]) throw new Error('Missing Next entry for ' + entry);
    const files = routes.get(url) ?? new Set();
    for (const file of pages[entry].filter(javascript)) files.add(file);
    let parent = entry;
    while (parent !== '/') {
      parent = posix.dirname(parent);
      const layout = pages[posix.join(parent, 'layout')] ?? [];
      for (const file of layout.filter(javascript)) files.add(file);
    }
    routes.set(url, files);
  }
  if (!routes.size) throw new Error('No Next app pages found');
  return routes;
}

// Next 15's react-loadable manifest maps module IDs to files but does not
// identify the importing pages. Match the Webpack import() loader emitted
// at the call site, e.g. r.e(42).then(r.bind(r,7)). Never execute a bundle.
export async function measureBundles(nextDir = build) {
  const manifest = async (name) => JSON.parse(await readFile(join(nextDir, name), 'utf8'));
  const paths = await manifest('app-path-routes-manifest.json');
  const { pages } = await manifest('app-build-manifest.json');
  const loads = await manifest('react-loadable-manifest.json');
  const initial = initialFiles(paths, pages);
  const sets = [...initial.values()];
  const shared = [...sets[0]].filter((file) => sets.every((files) => files.has(file)));

  const byId = new Map();
  const unattributed = new Set();
  for (const [key, { id, files }] of Object.entries(loads)) {
    if (!files.some(javascript)) continue;
    unattributed.add(key);
    const group = byId.get(id) ?? [];
    group.push({ key, files: files.filter(javascript) });
    byId.set(id, group);
  }

  const chunks = new Map();
  const routes = {};
  for (const url of [...initial.keys()].sort()) {
    const sync = initial.get(url);
    const reachable = new Set(sync);
    // The set iterator also visits newly added chunks and follows nested imports.
    for (const file of reachable) {
      if (!chunks.has(file)) {
        const bytes = await readFile(join(nextDir, file));
        const imports = bytes.toString().matchAll(/\.then\(([\w$]+)\.bind\(\1,(\d+)\)\)/g);
        chunks.set(file, {
          size: gzipSync(bytes, { level: 9 }).length,
          imports: Array.from(imports, (match) => Number(match[2])),
        });
      }
      for (const id of chunks.get(file).imports) {
        for (const load of byId.get(id) ?? []) {
          unattributed.delete(load.key);
          for (const asset of load.files) reachable.add(asset);
        }
      }
    }
    const size = (files) => [...files].reduce((sum, file) => sum + chunks.get(file).size, 0);
    const initialBytes = size(sync);
    routes[url] = {
      sharedBytes: size(shared),
      initialBytes,
      asyncBytes: size(reachable) - initialBytes,
    };
  }

  // A new compiler output format must not look like a free bundle reduction.
  if (unattributed.size) console.warn('Unattributed dynamic imports:', [...unattributed]);
  return { routes, unattributedImports: [...unattributed].sort() };
}
