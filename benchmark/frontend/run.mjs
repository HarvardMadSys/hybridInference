import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { mkdir, mkdtemp, readFile } from 'node:fs/promises';
import { loadavg, tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { parseArgs } from 'node:util';
import { measureBundles } from './bundle-size.mjs';
import { buildFrontend, serveFrontend } from './common/build-and-serve.mjs';
import { startMockGateway } from './common/mock-gateway.mjs';
import { machine } from './common/topology.mjs';
import { writeReport } from './common/report.mjs';
import { runAdminRouting } from './scenarios/admin-routing.mjs';

const { values: args } = parseArgs({
  options: {
    'bundle-only': { type: 'boolean' },
    cpus: { type: 'string' },
    output: { type: 'string' },
    runs: { type: 'string', default: '20' },
    warmup: { type: 'string', default: '2' },
    help: { type: 'boolean', short: 'h' },
  },
});

function count(name, min) {
  const n = Number(args[name]);
  if (!/^\d+$/.test(args[name]) || !Number.isSafeInteger(n) || n < min) {
    throw new Error(`--${name} must be an integer >= ${min}`);
  }
  return n;
}

async function run(signal) {
  const runs = args['bundle-only'] ? 0 : count('runs', 1);
  const warmup = runs ? count('warmup', 0) : 0;
  const host = machine(args.cpus);
  const git = (...cmd) =>
    execFileSync('git', cmd, { cwd: import.meta.dirname, encoding: 'utf8' }).trim();
  const digest = createHash('sha256');
  for (const name of [
    'run.mjs',
    'package-lock.json',
    'bundle-size.mjs',
    'common/build-and-serve.mjs',
    'common/topology.mjs',
    'fixtures/admin-routing.mjs',
    'scenarios/admin-routing.mjs',
    'common/mock-gateway.mjs',
  ]) {
    digest.update(await readFile(new URL(name, import.meta.url)));
  }
  const config = {
    runs,
    warmup,
    machine: host,
    node: process.version,
    harnessSha256: digest.digest('hex'),
  };
  const manifest = {
    version: 1,
    commit: git('rev-parse', 'HEAD'),
    dirty: Boolean(git('status', '--porcelain')),
    frontendDirty: Boolean(git('status', '--porcelain', '--', '../../apps/frontend')),
    frontendTree: git('rev-parse', 'HEAD:apps/frontend'),
    config,
  };
  const dir = args.output ? resolve(args.output) : await mkdtemp(join(tmpdir(), 'console-bench-'));
  if (args.output) await mkdir(dir);
  console.log('Frontend benchmark output:', dir);
  const gateway = await startMockGateway();
  let server, browser;
  const samples = [];
  try {
    await buildFrontend(gateway.url, signal);
    const bundles = await measureBundles();
    if (runs) {
      const { chromium } = await import('playwright');
      server = await serveFrontend(signal);
      browser = await chromium.launch({
        headless: true,
        handleSIGINT: false,
        handleSIGTERM: false,
      });
      config.browser = browser.version();
      for (let i = -warmup; i < runs; i++) {
        signal.throwIfAborted();
        if (i === 0) {
          manifest.startedAt = new Date().toISOString();
          manifest.load = loadavg();
        }
        const sample = await runAdminRouting({ browser, origin: server.origin, gateway });
        if (i >= 0) samples.push(sample);
        console.log(i < 0 ? 'Warm-up' : `Trial ${i + 1}/${runs}`, sample.timings);
      }
    }
    signal.throwIfAborted();
    await writeReport(dir, { manifest, bundles, samples });
    console.log('Report:', join(dir, 'summary.md'));
  } finally {
    try {
      await browser?.close();
    } finally {
      await Promise.all([server?.close(), gateway.close()]);
    }
  }
}

if (args.help) {
  console.log(
    'node run.mjs [--output NEW_DIR] [--runs 20] [--warmup 2] [--cpus 0,2] [--bundle-only]',
  );
} else {
  const controller = new AbortController();
  for (const event of ['SIGINT', 'SIGTERM']) process.once(event, () => controller.abort());
  await run(controller.signal);
}
