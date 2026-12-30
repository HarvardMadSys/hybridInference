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

function typingBlock({ totalKeys, ge32Count, maxDurationMs = 40, medianProcessingMs = 9.5, rafMedianMs = 22.5, rafMaxMs = 31.2 }) {
  return {
    totalKeys,
    reportedKeys: ge32Count,
    unreportedLt16: totalKeys - ge32Count,
    bucket16to24: 0,
    ge32Count,
    maxDurationMs,
    medianProcessingMs,
    rafSamples: totalKeys,
    rafMedianMs,
    rafMaxMs,
    loafCount: 0,
    maxLoafMs: 0,
    totalBlockingMs: 0,
  };
}

function stressResult({ dialogGe32 = 20, dialogMax = 40, dialogProc = 9.5 } = {}) {
  return {
    manifest: {
      version: 1,
      commit: 'fixture-stress',
      config: {
        scenario: 'admin-routing-stress',
        fixture: { models: 40, routes: 470, targetRoutes: 80, comparisonRoutes: 10 },
        runs: 2,
        warmup: 1,
        cpuThrottle: 4,
        netProfile: 'loopback',
        strictSingleModelRefresh: false,
        machine: { cpu: 'test' },
        node: '22',
        browser: 'test',
        harnessSha256: 'abc',
        harnessFiles: { 'run.mjs': 'abc' },
      },
    },
    bundles: {
      routes: { '/dashboard/admin/routing': { sharedBytes: 100, initialBytes: 300, asyncBytes: 0 } },
    },
    samples: [0, 1].map(() => ({
      timings: { initialMs: 120, switchMs: 45, editorColdMs: 55, editorWarmMs: 25 },
      typing: {
        weightTyping: typingBlock({ totalKeys: 16, ge32Count: 16 }),
        dialogTyping: typingBlock({
          totalKeys: 20,
          ge32Count: dialogGe32,
          maxDurationMs: dialogMax,
          medianProcessingMs: dialogProc,
          rafMedianMs: dialogGe32 ? 28.0 : 10.5,
          rafMaxMs: dialogGe32 ? 36.0 : 14.0,
        }),
      },
      requests: [
        { ...request, phase: 'initial', bytes: 100 },
        { ...request, phase: 'dialogTyping', path: '/admin/routing/reasoning-effort-preset', method: 'POST', bytes: 40 },
      ],
    })),
  };
}

test('writes, reads, renders, and compares admin-routing-stress reports and rejects config mismatches', async (t) => {
  const dir = await mkdtemp(join(tmpdir(), 'stress-report-'));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const base = stressResult();
  await writeReport(dir, base);
  const loaded = await readReport(dir);
  assert.deepEqual(loaded, base);

  // Candidate eliminates all >=32ms dialog keydowns (null maxDurationMs / medianProcessingMs).
  const candidate = stressResult({ dialogGe32: 0, dialogMax: null, dialogProc: null });
  const md = summary(loaded, candidate);
  assert.match(md, /Admin Routing Stress — Typing & Frame Metrics/);
  assert.match(md, /With 2 measured runs \(< 20\), nearest-rank p95 equals the sample max\./);
  assert.match(md, /keydown proc median covers reported >=16ms entries only/);
  assert.match(md, /weightTyping >=32ms \(%\) \| 100 \| 100 \| 0 \|/);
  assert.match(md, /dialogTyping >=32ms \(%\) \| 100 \| 0 \| -100 \|/);
  // Numeric base vs null candidate must render — for Change, never -40.
  assert.match(md, /dialogTyping keydown max \(ms\) \| 40 \| — \| — \|/);
  assert.match(
    md,
    /dialogTyping keydown proc median \(reported >=16ms only, ms\) \| 9\.5 \| — \| — \|/,
  );
  assert.match(md, /dialogTyping input->rAF median \(ms\) \| 28 \| 10\.5 \| -17\.5 \|/);
  assert.doesNotMatch(
    summary(result(Array.from({ length: 20 }, (_, i) => i + 1))),
    /nearest-rank p95 equals the sample max/,
  );

  for (const mutate of [
    (cfg) => (cfg.cpuThrottle = 1),
    (cfg) => (cfg.netProfile = 'realistic'),
    (cfg) => (cfg.strictSingleModelRefresh = true),
    (cfg) => (cfg.harnessFiles = { 'run.mjs': 'changed' }),
  ]) {
    const other = stressResult();
    mutate(other.manifest.config);
    assert.throws(() => summary(base, other), /Different benchmark configurations/);
  }
});
