import assert from 'node:assert/strict';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { metrics, readReport, summary, writeReport } from '../common/report.mjs';

const request = { method: 'GET', path: '/admin/routing/provider-routes', status: 200 };

function result(values = [5, 2, 4, 20]) {
  return {
    manifest: {
      version: 1,
      commit: 'fixture',
      config: {
        runs: values.length,
        warmup: 1,
        machine: { cpu: 'test' },
        node: '22',
        browser: 'test',
      },
    },
    bundles: { routes: { '/': { sharedBytes: 20, initialBytes: 90, asyncBytes: 0 } } },
    samples: values.map((saveMs) => ({
      timings: { initialMs: 50, switchMs: 7, editorMs: 9, saveMs },
      requests: [
        { ...request, phase: 'save', bytes: 12 },
        { ...request, phase: 'background', bytes: 6 },
      ],
    })),
  };
}

test('uses midpoint median and nearest-rank p95, keeps background traffic separate', () => {
  const trial = result();
  trial.samples[0].requests.push({ ...request, phase: 'save', bytes: 12 });
  const rows = metrics(trial);
  assert.equal(rows['save median (ms)'], 4.5);
  assert.equal(rows['save p95 (ms)'], 20);
  assert.equal(rows['save requests'], '1–2');
  assert.equal(rows['save response bytes'], '12–24');
  assert.equal(rows['background response bytes'], 6);
  assert.equal(metrics(result(Array.from({ length: 20 }, (_, i) => i + 1)))['save p95 (ms)'], 19);
});

test('reads back raw evidence and compares matching runs including changed page sets', async (t) => {
  const dir = await mkdtemp(join(tmpdir(), 'f00-report-'));
  t.after(() => rm(dir, { recursive: true, force: true }));
  await writeReport(dir, result());
  const left = await readReport(dir);
  assert.deepEqual(left, result());
  const right = result();
  for (const sample of right.samples) sample.requests[0].bytes = 3;
  right.bundles.routes['/new'] = { sharedBytes: 20, initialBytes: 70, asyncBytes: 5 };
  assert.match(summary(left, right), /save response bytes \| 12 \| 3 \| -9 \|/);
  assert.match(summary(left, right), /\/new initialBytes \| — \| 70 \| —/);
  await assert.rejects(writeReport(dir, right), /EEXIST/);
  right.manifest.config.browser = 'different';
  assert.throws(() => summary(left, right), /Different benchmark/);
});

test('rejects inconsistent network measurements before aggregating them', () => {
  for (const problem of [{ status: 503 }, { phase: 'typo' }, { bytes: null }, { bytes: -1 }]) {
    const trial = result();
    Object.assign(trial.samples[0].requests[0], problem);
    assert.throws(() => summary(trial), /Invalid request/);
  }
});

test('bundle-only mode requires no samples and rejects incomplete browser reports', () => {
  assert.match(summary(result([])), /Page JavaScript/);
  assert.doesNotMatch(summary(result([])), /Admin Routing/);
  const data = result([1]);
  data.samples[0].timings.saveMs = null;
  assert.throws(() => summary(data), /timing/);
  data.samples.length = 0;
  assert.throws(() => summary(data), /Sample count/);
});
