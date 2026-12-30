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
  const spec = SCENARIOS[scenarioOf(manifest)];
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
      Object.assign(rows, {
        [`${phase} totalKeys`]: agg.totalKeys,
        [`${phase} unreported <16ms`]: agg.unreportedLt16,
        [`${phase} 16–24ms`]: agg.bucket16to24,
        [`${phase} >=32ms`]: agg.ge32Count,
        [`${phase} >=32ms (%)`]: agg.ge32Pct,
        [`${phase} keydown max (ms)`]: agg.maxDurationMs,
        [`${phase} keydown proc median (reported >=16ms only, ms)`]: agg.medianProcessingMs,
        [`${phase} input->rAF median (ms)`]: agg.rafMedianMs,
        [`${phase} input->rAF max (ms)`]: agg.rafMaxMs,
        [`${phase} LoAF count`]: agg.loafCount,
        [`${phase} LoAF max (ms)`]: agg.maxLoafMs,
        [`${phase} LoAF totalBlocking (ms)`]: agg.totalBlockingMs,
      });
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

export function summary(base, candidate) {
  const { manifest } = base;
  if (candidate && !isDeepStrictEqual(manifest.config, candidate.manifest.config)) {
    const keys = new Set([...Object.keys(manifest.config), ...Object.keys(candidate.manifest.config)]);
    const diff = [...keys].filter((k) => !isDeepStrictEqual(manifest.config[k], candidate.manifest.config[k])).sort();
    throw new Error(
      `Different benchmark configurations (${diff.join(', ')}). Check the two manifest.json files.`,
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
  const envLine = [
    cpuThrottle !== undefined && `CPU ${cpuThrottle}x`,
    netProfile !== undefined && `Network ${netProfile}`,
    fixture?.models && `Fixture ${fixture.models} models / ${fixture.routes} routes (target ${fixture.targetRoutes})`,
    strictSingleModelRefresh && 'strict single-model refresh',
  ]
    .filter(Boolean)
    .join(' · ');
  const report = [
    '# Frontend benchmark',
    '',
    revision(manifest) + (candidate ? ' → ' + revision(candidate.manifest) : ''),
    '',
    `Node ${node} · ${machine.cpu} · CPUs ${machine.affinity ?? 'default'}`,
    ...(runs
      ? [`Scenario ${scenario} · Chromium ${browser} · ${warmup} warm-ups · ${runs} measured runs`]
      : []),
    ...(runs && envLine ? [envLine] : []),
    '',
    'Network sizes are raw JSON bytes. Gzip sizes count each JS file once per page. Initial includes shared JS.',
    ...(runs > 0 && runs < 20
      ? [`With ${runs} measured run${runs === 1 ? '' : 's'} (< 20), nearest-rank p95 equals the sample max.`]
      : []),
    ...(runs && scenario === 'admin-routing-stress'
      ? [
          'Event Timing keydown buckets use durationThreshold=16ms (8ms rounding) normalized by total dispatched keys; single keydown duration is a diagnostic signal, not page-level INP. keydown proc median covers reported >=16ms entries only (not all keystrokes). LoAF uses native entry.blockingDuration.',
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
      const isTyping = (k) =>
        spec.typingPhases.some(
          (p) => k.startsWith(p + ' ') && !k.endsWith(' requests') && !k.endsWith(' response bytes'),
        );
      table(`${spec.heading} — Typing & Frame Metrics`, isTyping);
      table(`${spec.heading} — Navigation, Dialog & Requests`, (k) => !k.startsWith('/') && !isTyping(k));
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
  const bundles = await read('bundle-sizes.json');
  const samples = manifest.config.runs ? await read(`scenarios/${scenarioOf(manifest)}.json`) : [];
  return { manifest, bundles, samples };
}
