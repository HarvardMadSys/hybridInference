import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { mkdir, mkdtemp, readFile } from 'node:fs/promises';
import { loadavg, tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { parseArgs } from 'node:util';
import { measureBundles } from './bundle-size.mjs';
import { buildFrontend, serveFrontend } from './common/build-and-serve.mjs';
import { parseCpuThrottle, parseNetProfile } from './common/cdp-metrics.mjs';
import { startMockGateway } from './common/mock-gateway.mjs';
import { writeReport } from './common/report.mjs';
import { machine } from './common/topology.mjs';
import { getFixtureMeta } from './fixtures/admin-routing.mjs';
import { runAdminRoutingStress } from './scenarios/admin-routing-stress.mjs';
import { runAdminRouting } from './scenarios/admin-routing.mjs';

export const SCENARIOS = Object.freeze(['admin-routing', 'admin-routing-stress']);

export const HARNESS_FILES = Object.freeze([
  'bundle-size.mjs',
  'common/build-and-serve.mjs',
  'common/cdp-metrics.mjs',
  'common/mock-gateway.mjs',
  'common/report.mjs',
  'common/topology.mjs',
  'compare.mjs',
  'fixtures/admin-routing.mjs',
  'package-lock.json',
  'run.mjs',
  'scenarios/admin-routing-stress.mjs',
  'scenarios/admin-routing.mjs',
]);

function parseCount(raw, name, min) {
  const n = Number(raw);
  if (!/^\d+$/.test(raw) || !Number.isSafeInteger(n) || n < min) {
    throw new Error(`--${name} must be an integer >= ${min}`);
  }
  return n;
}

export function parseRunOptions(argv = process.argv.slice(2)) {
  const { values: args } = parseArgs({
    args: argv,
    options: {
      'bundle-only': { type: 'boolean', default: false },
      scenario: { type: 'string', default: 'admin-routing' },
      cpus: { type: 'string' },
      'cpu-throttle': { type: 'string' },
      'net-profile': { type: 'string', default: 'loopback' },
      'strict-single-model-refresh': { type: 'boolean', default: false },
      output: { type: 'string' },
      runs: { type: 'string', default: '20' },
      warmup: { type: 'string', default: '2' },
      help: { type: 'boolean', short: 'h', default: false },
    },
  });

  if (args.help) return { help: true };

  const scenario = args.scenario;
  if (!SCENARIOS.includes(scenario)) {
    throw new Error(`--scenario must be one of: ${SCENARIOS.join(', ')}`);
  }
  const bundleOnly = Boolean(args['bundle-only']);
  const runs = bundleOnly ? 0 : parseCount(args.runs, 'runs', 1);
  const warmup = runs ? parseCount(args.warmup, 'warmup', 0) : 0;
  const defaultThrottle = scenario === 'admin-routing-stress' ? 4 : 1;
  const cpuThrottle = bundleOnly ? 1 : parseCpuThrottle(args['cpu-throttle'], defaultThrottle);
  const netProfile = bundleOnly ? 'loopback' : parseNetProfile(args['net-profile']);
  const strictSingleModelRefresh = Boolean(args['strict-single-model-refresh']);

  if (strictSingleModelRefresh && scenario !== 'admin-routing') {
    throw new Error('--strict-single-model-refresh is only supported with --scenario admin-routing');
  }

  return {
    help: false,
    bundleOnly,
    scenario,
    cpus: args.cpus,
    cpuThrottle,
    netProfile,
    strictSingleModelRefresh,
    output: args.output,
    runs,
    warmup,
  };
}

export async function computeHarnessDigests(baseUrl = import.meta.url) {
  const combined = createHash('sha256');
  const harnessFiles = {};
  for (const name of HARNESS_FILES) {
    const bytes = await readFile(new URL(name, baseUrl));
    const fileDigest = createHash('sha256').update(bytes).digest('hex');
    harnessFiles[name] = fileDigest;
    combined.update(name + '\0');
    combined.update(bytes);
  }
  return {
    harnessSha256: combined.digest('hex'),
    harnessFiles,
  };
}

function logTrial(prefix, scenario, sample) {
  if (scenario === 'admin-routing-stress') {
    const w = sample.typing.weightTyping;
    const d = sample.typing.dialogTyping;
    console.log(prefix, {
      ...sample.timings,
      weightGe32: `${w.ge32Count}/${w.totalKeys}`,
      weightRafMedMs: w.rafMedianMs !== null ? +w.rafMedianMs.toFixed(2) : null,
      dialogGe32: `${d.ge32Count}/${d.totalKeys}`,
      dialogRafMedMs: d.rafMedianMs !== null ? +d.rafMedianMs.toFixed(2) : null,
      loaf: w.loafCount + d.loafCount,
    });
    return;
  }
  console.log(prefix, sample.timings);
}

async function run(options, signal) {
  const {
    scenario,
    runs,
    warmup,
    cpus,
    cpuThrottle,
    netProfile,
    strictSingleModelRefresh,
    output,
  } = options;
  const host = machine(cpus);
  const git = (...cmd) =>
    execFileSync('git', cmd, { cwd: import.meta.dirname, encoding: 'utf8' }).trim();
  const { harnessSha256, harnessFiles } = await computeHarnessDigests();
  const config = {
    scenario,
    fixture: getFixtureMeta(scenario),
    runs,
    warmup,
    cpuThrottle,
    netProfile,
    strictSingleModelRefresh,
    machine: host,
    node: process.version,
    harnessSha256,
    harnessFiles,
  };
  const manifest = {
    version: 1,
    commit: git('rev-parse', 'HEAD'),
    dirty: Boolean(git('status', '--porcelain')),
    frontendDirty: Boolean(git('status', '--porcelain', '--', '../../apps/frontend')),
    frontendTree: git('rev-parse', 'HEAD:apps/frontend'),
    config,
  };
  const dir = output ? resolve(output) : await mkdtemp(join(tmpdir(), 'console-bench-'));
  if (output) await mkdir(dir);
  console.log('Frontend benchmark output:', dir);
  const gateway = await startMockGateway({ fixture: scenario });
  let server;
  let browser;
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
      const runner = scenario === 'admin-routing-stress' ? runAdminRoutingStress : runAdminRouting;
      for (let i = -warmup; i < runs; i += 1) {
        signal.throwIfAborted();
        if (i === 0) {
          manifest.startedAt = new Date().toISOString();
          manifest.load = loadavg();
        }
        const sample = await runner({
          browser,
          origin: server.origin,
          gateway,
          cpuThrottle,
          netProfile,
          strictSingleModelRefresh,
        });
        if (i >= 0) samples.push(sample);
        logTrial(i < 0 ? 'Warm-up' : `Trial ${i + 1}/${runs}`, scenario, sample);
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

const USAGE = [
  'node run.mjs [--scenario admin-routing|admin-routing-stress]',
  '             [--output NEW_DIR] [--runs 20] [--warmup 2] [--cpus 0,2]',
  '             [--cpu-throttle RATE] [--net-profile loopback|realistic]',
  '             [--strict-single-model-refresh] [--bundle-only]',
].join('\n');

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const options = parseRunOptions();
  if (options.help) {
    console.log(USAGE);
  } else {
    const controller = new AbortController();
    for (const event of ['SIGINT', 'SIGTERM']) process.once(event, () => controller.abort());
    await run(options, controller.signal);
  }
}
