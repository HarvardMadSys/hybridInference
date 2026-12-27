import assert from 'node:assert/strict';
import test from 'node:test';
import { HARNESS_FILES, computeHarnessDigests, parseRunOptions } from '../run.mjs';
import { assertSaveCoverageRefresh } from '../scenarios/admin-routing.mjs';

const model = 'bench-02';
const allPath = '/admin/routing/provider-routes';
const singlePath = `${allPath}/${model}`;

test('strict single-model refresh accepts single-model GET and rejects full-catalog regression', () => {
  assert.doesNotThrow(() =>
    assertSaveCoverageRefresh([{ phase: 'save', method: 'GET', path: singlePath }], {
      model,
      strictSingleModelRefresh: true,
    }),
  );

  assert.throws(
    () =>
      assertSaveCoverageRefresh([{ phase: 'save', method: 'GET', path: allPath }], {
        model,
        strictSingleModelRefresh: true,
      }),
    /regressed to full-catalog refresh/,
  );

  assert.throws(
    () =>
      assertSaveCoverageRefresh(
        [
          { phase: 'save', method: 'GET', path: singlePath },
          { phase: 'save', method: 'GET', path: allPath },
        ],
        { model, strictSingleModelRefresh: true },
      ),
    /regressed to full-catalog refresh/,
  );

  assert.throws(
    () =>
      assertSaveCoverageRefresh(
        [
          { phase: 'save', method: 'GET', path: singlePath },
          { phase: 'save', method: 'GET', path: singlePath },
        ],
        { model, strictSingleModelRefresh: true },
      ),
    /Expected exactly 1 single-model/,
  );

  assert.throws(
    () => assertSaveCoverageRefresh([], { model, strictSingleModelRefresh: true }),
    /Expected exactly 1 single-model/,
  );
});

test('legacy lenient mode accepts either single-model or full-catalog refresh for F00 replays', () => {
  for (const path of [allPath, singlePath]) {
    assert.doesNotThrow(() =>
      assertSaveCoverageRefresh([{ phase: 'save', method: 'GET', path }], {
        model,
        strictSingleModelRefresh: false,
      }),
    );
  }
  assert.throws(
    () => assertSaveCoverageRefresh([], { model, strictSingleModelRefresh: false }),
    /did not refresh reasoning coverage/,
  );
});

test('parseRunOptions sets scenario-aware defaults and validates CLI flags', () => {
  const defaultOpts = parseRunOptions([]);
  assert.equal(defaultOpts.scenario, 'admin-routing');
  assert.equal(defaultOpts.cpuThrottle, 1);
  assert.equal(defaultOpts.netProfile, 'loopback');
  assert.equal(defaultOpts.strictSingleModelRefresh, false);
  assert.equal(defaultOpts.runs, 20);
  assert.equal(defaultOpts.warmup, 2);

  const stressOpts = parseRunOptions(['--scenario', 'admin-routing-stress']);
  assert.equal(stressOpts.scenario, 'admin-routing-stress');
  assert.equal(stressOpts.cpuThrottle, 4);
  assert.equal(stressOpts.netProfile, 'loopback');

  const overridden = parseRunOptions([
    '--scenario',
    'admin-routing-stress',
    '--cpu-throttle',
    '4',
    '--runs',
    '6',
    '--runs',
    '3',
    '--net-profile',
    'realistic',
  ]);
  assert.equal(overridden.runs, 3);
  assert.equal(overridden.netProfile, 'realistic');

  const smokeOpts = parseRunOptions([
    '--runs',
    '1',
    '--warmup',
    '0',
    '--strict-single-model-refresh',
  ]);
  assert.equal(smokeOpts.runs, 1);
  assert.equal(smokeOpts.warmup, 0);
  assert.equal(smokeOpts.strictSingleModelRefresh, true);

  assert.throws(
    () => parseRunOptions(['--scenario', 'admin-routing-stress', '--strict-single-model-refresh']),
    /only supported with --scenario admin-routing/,
  );
  assert.throws(() => parseRunOptions(['--scenario', 'unknown']), /--scenario/);
});

test('computeHarnessDigests hashes every harness script including CDP and stress modules', async () => {
  const { harnessSha256, harnessFiles } = await computeHarnessDigests();
  assert.match(harnessSha256, /^[a-f0-9]{64}$/);
  assert.deepEqual(Object.keys(harnessFiles).sort(), [...HARNESS_FILES].sort());
  assert.ok('common/cdp-metrics.mjs' in harnessFiles);
  assert.ok('scenarios/admin-routing-stress.mjs' in harnessFiles);
  for (const digest of Object.values(harnessFiles)) {
    assert.match(digest, /^[a-f0-9]{64}$/);
  }
});
