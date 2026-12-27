import { mkdir, readFile, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { isDeepStrictEqual } from 'node:util';

const phases = ['initial', 'switch', 'editor', 'save'];
const groups = [...phases, 'background'];
const sizes = ['sharedBytes', 'initialBytes', 'asyncBytes'];

function distribution(values) {
  const v = values.toSorted((a, b) => a - b);
  const n = v.length;
  if (!n || v.some((x) => !Number.isFinite(x) || x < 0)) throw new Error('Invalid timing sample');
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
  if (samples.length !== runs) throw new Error('Sample count does not match the manifest');
  const rows = {};
  if (runs) {
    for (const { requests } of samples) {
      if (
        !Array.isArray(requests) ||
        !requests.length ||
        requests.some(
          ({ phase, status, bytes, path, method }) =>
            !groups.includes(phase) ||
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
    for (const phase of phases) {
      const [median, p95] = distribution(samples.map((s) => s.timings[phase + 'Ms']));
      rows[phase + ' median (ms)'] = median;
      rows[phase + ' p95 (ms)'] = p95;
    }
    for (const phase of groups) {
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
    throw new Error('Different benchmark configurations. Check the two manifest.json files.');
  }
  const { runs, warmup, node, browser, machine } = manifest.config;
  const revision = (m) => m.commit.slice(0, 10) + (m.dirty ? ' (modified)' : '');
  const report = [
    '# Frontend benchmark',
    '',
    revision(manifest) + (candidate ? ' → ' + revision(candidate.manifest) : ''),
    '',
    `Node ${node} · ${machine.cpu} · CPUs ${machine.affinity ?? 'default'}`,
    ...(runs ? [`Chromium ${browser} · ${warmup} warm-ups · ${runs} measured runs`] : []),
    '',
    'Network sizes are raw JSON bytes. Gzip sizes count each JS file once per page. Initial includes shared JS.',
    '',
  ];
  const a = metrics(base);
  const b = candidate && metrics(candidate);
  const keys = [...new Set([...Object.keys(a), ...Object.keys(b ?? {})])];
  const table = (heading, filter) => {
    report.push(
      '## ' + heading,
      '',
      b ? '| Metric | Base | Candidate | Change |' : '| Metric | Value |',
      b ? '|---|---:|---:|---:|' : '|---|---:|',
    );
    for (const key of keys.filter(filter)) {
      const values = [key, show(a[key])];
      if (b) {
        const diff = b[key] - a[key];
        values.push(show(b[key]), Number.isFinite(diff) ? show(diff) : '—');
      }
      report.push('| ' + values.join(' | ') + ' |');
    }
    report.push('');
  };
  if (runs) table('Admin Routing', (k) => !k.startsWith('/'));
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
  const text = summary(result);
  await save('bundle-sizes.json', result.bundles);
  if (result.samples.length) {
    await mkdir(join(dir, 'scenarios'));
    await save('scenarios/admin-routing.json', result.samples);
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
  const samples = manifest.config.runs ? await read('scenarios/admin-routing.json') : [];
  return { manifest, bundles, samples };
}
