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

function stressResult({ dialogGe32 = 20, dialogMax = 40, dialogProc = 9.5, cpuThrottle = 4 } = {}) {
  return {
    manifest: {
      version: 1,
      commit: 'fixture-stress',
      config: {
        scenario: 'admin-routing-stress',
        fixture: { models: 40, routes: 470, targetRoutes: 80, comparisonRoutes: 10 },
        runs: 2,
        warmup: 1,
        cpuThrottle,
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
        weightTyping: {
          totalKeys: 16,
          reportedKeys: 16,
          unreportedLt16: 0,
          bucket16to24: 0,
          ge32Count: 16,
          maxDurationMs: 40,
          medianProcessingMs: 9.1,
          rafSamples: 16,
          rafMedianMs: 22.5,
          rafMaxMs: 31.2,
          loafCount: 0,
          maxLoafMs: 0,
          totalBlockingMs: 0,
        },
        dialogTyping: {
          totalKeys: 20,
          reportedKeys: dialogGe32,
          unreportedLt16: 20 - dialogGe32,
          bucket16to24: 0,
          ge32Count: dialogGe32,
          maxDurationMs: dialogMax,
          medianProcessingMs: dialogProc,
          rafSamples: 20,
          rafMedianMs: dialogGe32 ? 28.0 : 10.5,
          rafMaxMs: dialogGe32 ? 36.0 : 14.0,
          loafCount: 0,
          maxLoafMs: 0,
          totalBlockingMs: 0,
        },
      },
      requests: [
        { ...request, phase: 'initial', bytes: 100 },
        { ...request, phase: 'dialogTyping', path: '/admin/routing/reasoning-effort-preset', method: 'POST', bytes: 40 },
      ],
    })),
  };
}

test('writes, reads, renders, and compares admin-routing-stress reports cleanly', async (t) => {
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
  assert.match(md, /weightTyping >=32ms \(%\) \| 100 \| 100 \| 0 \|/);
  assert.match(md, /dialogTyping >=32ms \(%\) \| 100 \| 0 \| -100 \|/);
  // Comparing numeric base vs null candidate must render — for Change, never -40.
  assert.match(md, /dialogTyping keydown max \(ms\) \| 40 \| — \| — \|/);
  assert.match(md, /dialogTyping input->rAF median \(ms\) \| 28 \| 10\.5 \| -17\.5 \|/);
});

test('refuses comparison when scenario, cpuThrottle, netProfile, strict flag, or harness digest differs', () => {
  const base = stressResult();
  for (const mutate of [
    (cfg) => {
      cfg.cpuThrottle = 1;
    },
    (cfg) => {
      cfg.netProfile = 'realistic';
    },
    (cfg) => {
      cfg.strictSingleModelRefresh = true;
    },
    (cfg) => {
      cfg.harnessFiles = { 'run.mjs': 'changed' };
    },
  ]) {
    const other = stressResult();
    mutate(other.manifest.config);
    assert.throws(() => summary(base, other), /Different benchmark configurations/);
  }
});
