import assert from 'node:assert/strict';
import test from 'node:test';
import { HARNESS_FILES, computeHarnessDigests, parseRunOptions } from '../run.mjs';
import { assertSaveCoverageRefresh } from '../scenarios/admin-routing.mjs';

const model = 'bench-02';
const allPath = '/admin/routing/provider-routes';
const singlePath = `${allPath}/${model}`;
const get = (path) => ({ phase: 'save', method: 'GET', path });

test('strict single-model refresh rejects full-catalog regression while lenient mode preserves F00 replays', () => {
  assert.doesNotThrow(() =>
    assertSaveCoverageRefresh([get(singlePath)], { model, strictSingleModelRefresh: true }),
  );
  for (const bad of [[get(allPath)], [get(singlePath), get(allPath)]]) {
    assert.throws(
      () => assertSaveCoverageRefresh(bad, { model, strictSingleModelRefresh: true }),
      /regressed to full-catalog refresh/,
    );
  }
  for (const bad of [[], [get(singlePath), get(singlePath)]]) {
    assert.throws(
      () => assertSaveCoverageRefresh(bad, { model, strictSingleModelRefresh: true }),
      /Expected exactly 1 single-model/,
    );
  }
  for (const path of [allPath, singlePath]) {
    assert.doesNotThrow(() =>
      assertSaveCoverageRefresh([get(path)], { model, strictSingleModelRefresh: false }),
    );
  }
  assert.throws(
    () => assertSaveCoverageRefresh([], { model, strictSingleModelRefresh: false }),
    /did not refresh reasoning coverage/,
  );
});

test('parseRunOptions validates scenario defaults, overrides, and harness SHA-256 digests', async () => {
  const base = parseRunOptions([]);
  assert.equal(base.scenario, 'admin-routing');
  assert.equal(base.cpuThrottle, 1);
  assert.equal(base.strictSingleModelRefresh, false);

  const stress = parseRunOptions(['--scenario', 'admin-routing-stress', '--runs', '6', '--runs', '3', '--net-profile', 'realistic']);
  assert.equal(stress.cpuThrottle, 4);
  assert.equal(stress.runs, 3);
  assert.equal(stress.netProfile, 'realistic');

  const smoke = parseRunOptions(['--runs', '1', '--warmup', '0', '--strict-single-model-refresh']);
  assert.equal(smoke.runs, 1);
  assert.equal(smoke.warmup, 0);
  assert.equal(smoke.strictSingleModelRefresh, true);

  assert.throws(
    () => parseRunOptions(['--scenario', 'admin-routing-stress', '--strict-single-model-refresh']),
    /only supported with --scenario admin-routing/,
  );
  assert.throws(() => parseRunOptions(['--scenario', 'unknown']), /--scenario/);

  const { harnessSha256, harnessFiles } = await computeHarnessDigests();
  assert.match(harnessSha256, /^[a-f0-9]{64}$/);
  assert.deepEqual(Object.keys(harnessFiles).sort(), [...HARNESS_FILES].sort());
});
