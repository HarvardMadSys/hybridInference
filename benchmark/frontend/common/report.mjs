import { mkdir, readFile, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { isDeepStrictEqual } from 'node:util';
import { aggregateTypingSamples } from './cdp-metrics.mjs';

const SCENARIOS = {
  'admin-routing': {
    heading: 'Admin Routing',
    timingPhases: ['initial', 'switch', 'editor', 'save'],
    requestGroups: ['initial', 'switch', 'editor', 'save', 'background'],
    typingPhases: [],
  },
  'admin-routing-stress': {
    heading: 'Admin Routing Stress',
    timingPhases: ['initial', 'switch', 'editorCold', 'editorWarm'],
    requestGroups: [
      'initial',
      'switch',
      'editorCold',
      'editorWarm',
      'weightTyping',
      'dialogTyping',
      'background',
    ],
    typingPhases: ['weightTyping', 'dialogTyping'],
  },
};

const sizes = ['sharedBytes', 'initialBytes', 'asyncBytes'];

function scenarioOf(manifest) {
  const name = manifest?.config?.scenario ?? 'admin-routing';
  if (!Object.hasOwn(SCENARIOS, name)) {
    throw new Error(`Unsupported frontend benchmark scenario: ${name}`);
  }
  return name;
}

function distribution(values) {
  const v = values.toSorted((a, b) => a - b);
  const n = v.length;
  if (!n || v.some((x) => typeof x !== 'number' || !Number.isFinite(x) || x < 0)) {
    throw new Error('Invalid timing sample');
  }
  return [(v[(n - 1) >> 1] + v[n >> 1]) / 2, v[Math.ceil(n * 0.95) - 1]];
}

// Keep every sample. Fluctuating counts and sizes are ranges, never rounded
// averages that could conceal a duplicate request on a single trial.
function range(values) {
  const [min, max] = [Math.min(...values), Math.max(...values)];
  return min === max ? min : `${min}–${max}`;
}

export function metrics({ manifest, bundles, samples }) {
  const { runs } = manifest.config;
  const scenario = scenarioOf(manifest);
  const spec = SCENARIOS[scenario];
  if (samples.length !== runs) throw new Error('Sample count does not match the manifest');
  const rows = {};
  if (runs) {
    for (const { requests } of samples) {
      if (
        !Array.isArray(requests) ||
        !requests.length ||
        requests.some(
          ({ phase, status, bytes, path, method }) =>
            !spec.requestGroups.includes(phase) ||
            status !== 200 ||
            !Number.isSafeInteger(bytes) ||
            bytes < 0 ||
            !path?.startsWith('/admin/') ||
            !method,
        )
      ) {
        throw new Error('Invalid request sample');
      }
    }
    for (const phase of spec.timingPhases) {
      const [median, p95] = distribution(samples.map((s) => s.timings?.[phase + 'Ms']));
      rows[phase + ' median (ms)'] = median;
      rows[phase + ' p95 (ms)'] = p95;
    }
    for (const phase of spec.typingPhases) {
      const agg = aggregateTypingSamples(samples.map((s) => s.typing?.[phase]));
      rows[`${phase} totalKeys`] = agg.totalKeys;
      rows[`${phase} unreported <16ms`] = agg.unreportedLt16;
      rows[`${phase} 16–24ms`] = agg.bucket16to24;
      rows[`${phase} >=32ms`] = agg.ge32Count;
      rows[`${phase} >=32ms (%)`] = agg.ge32Pct;
      rows[`${phase} keydown max (ms)`] = agg.maxDurationMs;
      rows[`${phase} keydown proc median (ms)`] = agg.medianProcessingMs;
      rows[`${phase} input->rAF median (ms)`] = agg.rafMedianMs;
      rows[`${phase} input->rAF max (ms)`] = agg.rafMaxMs;
      rows[`${phase} LoAF count`] = agg.loafCount;
      rows[`${phase} LoAF max (ms)`] = agg.maxLoafMs;
      rows[`${phase} LoAF totalBlocking (ms)`] = agg.totalBlockingMs;
    }
    for (const phase of spec.requestGroups) {
      const batch = samples.map((s) => s.requests.filter((r) => r.phase === phase));
      rows[phase + ' requests'] = range(batch.map((r) => r.length));
      rows[phase + ' response bytes'] = range(
        batch.map((list) => list.reduce((sum, r) => sum + r.bytes, 0)),
      );
    }
  }
  for (const [path, page] of Object.entries(bundles.routes)) {
    for (const key of sizes) {
      if (!Number.isSafeInteger(page[key]) || page[key] < 0)
        throw new Error('Invalid size for ' + path);
      rows[path + ' ' + key] = page[key];
    }
  }
  if (!Object.keys(bundles.routes).length) throw new Error('Empty bundle report');
  return rows;
}

const show = (v) => (typeof v === 'number' ? +v.toFixed(2) : (v ?? '—'));

function diffConfigKeys(left, right) {
  const keys = new Set([...Object.keys(left ?? {}), ...Object.keys(right ?? {})]);
  return [...keys].filter((key) => !isDeepStrictEqual(left?.[key], right?.[key])).sort();
}

export function summary(base, candidate) {
  const { manifest } = base;
  if (candidate && !isDeepStrictEqual(manifest.config, candidate.manifest.config)) {
    const mismatch = diffConfigKeys(manifest.config, candidate.manifest.config);
    throw new Error(
      `Different benchmark configurations (${mismatch.join(', ')}). Check the two manifest.json files.`,
    );
  }
  const scenario = scenarioOf(manifest);
  const spec = SCENARIOS[scenario];
  const {
    runs,
    warmup,
    node,
    browser,
    machine,
    cpuThrottle,
    netProfile,
    strictSingleModelRefresh,
    fixture,
  } = manifest.config;
  const revision = (m) => m.commit.slice(0, 10) + (m.dirty ? ' (modified)' : '');
  const runMeta = [];
  if (runs) {
    runMeta.push(
      `Scenario ${scenario} · Chromium ${browser} · ${warmup} warm-ups · ${runs} measured runs`,
    );
    const envBits = [];
    if (cpuThrottle !== undefined) envBits.push(`CPU ${cpuThrottle}x`);
    if (netProfile !== undefined) envBits.push(`Network ${netProfile}`);
    if (fixture?.models && fixture?.routes) {
      envBits.push(
        `Fixture ${fixture.models} models / ${fixture.routes} routes (target ${fixture.targetRoutes})`,
      );
    }
    if (strictSingleModelRefresh) envBits.push('strict single-model refresh');
    if (envBits.length) runMeta.push(envBits.join(' · '));
  }
  const report = [
    '# Frontend benchmark',
    '',
    revision(manifest) + (candidate ? ' → ' + revision(candidate.manifest) : ''),
    '',
    `Node ${node} · ${machine.cpu} · CPUs ${machine.affinity ?? 'default'}`,
    ...runMeta,
    '',
    'Network sizes are raw JSON bytes. Gzip sizes count each JS file once per page. Initial includes shared JS.',
    ...(runs && scenario === 'admin-routing-stress'
      ? [
          'Event Timing keydown buckets use durationThreshold=16ms (8ms rounding) normalized by total dispatched keys; single keydown duration is a diagnostic signal, not page-level INP. LoAF uses native entry.blockingDuration.',
        ]
      : []),
    '',
  ];
  const a = metrics(base);
  const b = candidate && metrics(candidate);
  const keys = [...new Set([...Object.keys(a), ...Object.keys(b ?? {})])];
  const table = (heading, filter) => {
    const selected = keys.filter(filter);
    if (!selected.length) return;
    report.push(
      '## ' + heading,
      '',
      b ? '| Metric | Base | Candidate | Change |' : '| Metric | Value |',
      b ? '|---|---:|---:|---:|' : '|---|---:|',
    );
    for (const key of selected) {
      const values = [key, show(a[key])];
      if (b) {
        const diff =
          typeof a[key] === 'number' && typeof b[key] === 'number' ? b[key] - a[key] : NaN;
        values.push(show(b[key]), Number.isFinite(diff) ? show(diff) : '—');
      }
      report.push('| ' + values.join(' | ') + ' |');
    }
    report.push('');
  };
  if (runs) {
    if (spec.typingPhases.length) {
      const isTypingMetric = (k) =>
        spec.typingPhases.some(
          (phase) =>
            k.startsWith(phase + ' ') &&
            !k.endsWith(' requests') &&
            !k.endsWith(' response bytes'),
        );
      table(`${spec.heading} — Typing & Frame Metrics`, isTypingMetric);
      table(`${spec.heading} — Navigation, Dialog & Requests`, (k) => !k.startsWith('/') && !isTypingMetric(k));
    } else {
      table(spec.heading, (k) => !k.startsWith('/'));
    }
  }
  for (const run of [base, candidate].filter(Boolean)) {
    const missing = run.bundles.unattributedImports?.length;
    if (missing)
      report.push(
        `${revision(run.manifest)} has ${missing} unassigned dynamic imports. Async sizes are incomplete.`,
        '',
      );
  }
  table('Page JavaScript (gzip bytes)', (k) => k.startsWith('/'));
  return report.join('\n');
}

export async function writeReport(dir, result) {
  const save = (file, data) =>
    writeFile(join(dir, file), JSON.stringify(data, null, 2) + '\n', { flag: 'wx' });
  const scenario = scenarioOf(result.manifest);
  const text = summary(result);
  await save('bundle-sizes.json', result.bundles);
  if (result.samples.length) {
    await mkdir(join(dir, 'scenarios'));
    await save(`scenarios/${scenario}.json`, result.samples);
  }
  await writeFile(join(dir, 'summary.md'), text, { flag: 'wx' });
  // Only a complete run gets a manifest the comparator can open.
  await save('manifest.json', result.manifest);
}

export async function readReport(dir) {
  const read = async (file) => JSON.parse(await readFile(join(dir, file), 'utf8'));
  const manifest = await read('manifest.json');
  if (manifest.version !== 1) throw new Error('Unsupported frontend report version');
  const scenario = scenarioOf(manifest);
  const bundles = await read('bundle-sizes.json');
  const samples = manifest.config.runs ? await read(`scenarios/${scenario}.json`) : [];
  return { manifest, bundles, samples };
}
