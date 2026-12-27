import assert from 'node:assert/strict';
import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { gzipSync } from 'node:zlib';
import { measureBundles } from '../bundle-size.mjs';

async function fixture(t, assets) {
  const dir = await mkdtemp(join(tmpdir(), 'routing-build-'));
  t.after(() => rm(dir, { force: true, recursive: true }));
  for (const [name, data] of Object.entries(assets)) {
    await writeFile(join(dir, name), typeof data === 'string' ? data : JSON.stringify(data));
  }
  return dir;
}

test('counts each JS file once per page, including layouts and nested dynamic imports', async (t) => {
  const entry = '/admin/(tabs)/[model]/page';
  const js = {
    'shared.js': '/* shared */',
    'layout.js': '/* layout */',
    'home.js': '/* no dynamic imports */',
    'model.js': 'r.e(42).then(r.bind(r,7));r.e(43).then(r.bind(r,8))',
    'chart.js': 's.e(44).then(s.bind(s,9))',
    'detail.js': '/* detail */',
  };
  const size = (file) => gzipSync(js[file], { level: 9 }).length;
  const dir = await fixture(t, {
    ...js,
    'app-path-routes-manifest.json': {
      '/page': '/',
      [entry]: '/admin/[model]',
      '/healthz/route': '/healthz',
      '/_not-found/page': '/_not-found',
    },
    'app-build-manifest.json': {
      pages: {
        '/layout': ['shared.js', 'ignore.css'],
        '/page': ['home.js'],
        '/admin/(tabs)/layout': ['layout.js'],
        [entry]: ['model.js', 'shared.js'],
      },
    },
    'react-loadable-manifest.json': {
      chart: { id: 7, files: ['chart.js', 'ignore.css', 'layout.js'] },
      alias: { id: 8, files: ['chart.js'] },
      detail: { id: 9, files: ['detail.js'] },
    },
  });
  const sharedBytes = size('shared.js');
  assert.deepEqual(await measureBundles(dir), {
    routes: {
      '/': { sharedBytes, initialBytes: sharedBytes + size('home.js'), asyncBytes: 0 },
      '/admin/[model]': {
        sharedBytes,
        initialBytes: sharedBytes + size('layout.js') + size('model.js'),
        asyncBytes: size('chart.js') + size('detail.js'),
      },
    },
    unattributedImports: [],
  });
});

test('a missing page chunk fails the report instead of reporting a smaller page', async (t) => {
  const dir = await fixture(t, {
    'app-path-routes-manifest.json': { '/page': '/' },
    'app-build-manifest.json': { pages: { '/page': ['missing.js'] } },
    'react-loadable-manifest.json': {},
  });
  await assert.rejects(measureBundles(dir), /missing\.js/);
});
