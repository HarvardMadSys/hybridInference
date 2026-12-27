import assert from 'node:assert/strict';
import test from 'node:test';
import {
  NET_PROFILES,
  aggregateTypingSamples,
  attachCdpSession,
  parseCpuThrottle,
  parseNetProfile,
  summarizeTypingMetrics,
} from '../common/cdp-metrics.mjs';

test('parseCpuThrottle and parseNetProfile validate bounds and allowed profiles', () => {
  assert.equal(parseCpuThrottle(undefined, 4), 4);
  assert.equal(parseCpuThrottle('1'), 1);
  assert.equal(parseCpuThrottle('4'), 4);
  assert.equal(parseCpuThrottle('2.5'), 2.5);
  for (const bad of ['0', '-1', '0.5', 'NaN', 'fast', '']) {
    assert.throws(() => parseCpuThrottle(bad), /--cpu-throttle/);
  }
  assert.equal(parseNetProfile(), 'loopback');
  assert.equal(parseNetProfile('loopback'), 'loopback');
  assert.equal(parseNetProfile('realistic'), 'realistic');
  assert.throws(() => parseNetProfile('3g'), /--net-profile/);
});

test('summarizeTypingMetrics normalizes buckets against totalKeys and avoids 0-filling unreported keys', () => {
  const allFast = summarizeTypingMetrics({
    totalKeys: 16,
    keydownEntries: [],
    inputRafSamples: [{ rafMs: 4.2 }, { rafMs: 6.8 }, { rafMs: 9.1 }],
    loafEntries: [],
  });
  assert.equal(allFast.totalKeys, 16);
  assert.equal(allFast.reportedKeys, 0);
  assert.equal(allFast.unreportedLt16, 16);
  assert.equal(allFast.bucket16to24, 0);
  assert.equal(allFast.ge32Count, 0);
  assert.equal(allFast.maxDurationMs, null);
  assert.equal(allFast.medianProcessingMs, null);
  assert.equal(allFast.rafMedianMs, 6.8);
  assert.equal(allFast.rafMaxMs, 9.1);
  assert.equal(allFast.loafCount, 0);
  assert.equal(allFast.maxLoafMs, 0);
  assert.equal(allFast.totalBlockingMs, 0);
  assert.equal('p95DurationMs' in allFast, false);
  assert.equal('inpMs' in allFast, false);

  const mixed = summarizeTypingMetrics({
    totalKeys: 20,
    keydownEntries: [
      { duration: 16, processingMs: 3.0 },
      { duration: 24, processingMs: 4.5 },
      { duration: 32, processingMs: 8.0 },
      { duration: 40, processingMs: 10.0 },
      { duration: 48, processingMs: 12.0 },
    ],
    inputRafSamples: [12, 18, 22, 30],
    // Native entry.blockingDuration can differ from duration - 50 (spec allows render/script exclusions).
    loafEntries: [
      { duration: 92, blockingDuration: 31 },
      { duration: 64, blockingDuration: 11.5 },
    ],
  });
  assert.equal(mixed.totalKeys, 20);
  assert.equal(mixed.reportedKeys, 5);
  assert.equal(mixed.unreportedLt16, 15);
  assert.equal(mixed.bucket16to24, 2);
  assert.equal(mixed.ge32Count, 3);
  assert.equal(mixed.unreportedLt16 + mixed.bucket16to24 + mixed.ge32Count, 20);
  assert.equal(mixed.maxDurationMs, 48);
  assert.equal(mixed.medianProcessingMs, 8.0);
  assert.equal(mixed.rafMedianMs, 20);
  assert.equal(mixed.rafMaxMs, 30);
  assert.equal(mixed.loafCount, 2);
  assert.equal(mixed.maxLoafMs, 92);
  assert.equal(mixed.totalBlockingMs, 42.5);
});

test('summarizeTypingMetrics rejects more keydown entries than dispatched keys', () => {
  assert.throws(
    () =>
      summarizeTypingMetrics({
        totalKeys: 2,
        keydownEntries: [
          { duration: 16, processingMs: 2 },
          { duration: 24, processingMs: 3 },
          { duration: 32, processingMs: 4 },
        ],
      }),
    /Observed 3 keydown/,
  );
});

test('aggregateTypingSamples pools totalKeys across trials and computes exact >=32ms percentage', () => {
  const trial1 = summarizeTypingMetrics({
    totalKeys: 16,
    keydownEntries: Array.from({ length: 16 }, () => ({ duration: 32, processingMs: 8 })),
    inputRafSamples: [18, 22],
    loafEntries: [],
  });
  const trial2 = summarizeTypingMetrics({
    totalKeys: 16,
    keydownEntries: Array.from({ length: 8 }, () => ({ duration: 24, processingMs: 4 })),
    inputRafSamples: [10, 14],
    loafEntries: [{ duration: 75, blockingDuration: 20 }],
  });
  const agg = aggregateTypingSamples([trial1, trial2]);
  assert.equal(agg.totalKeys, 32);
  assert.equal(agg.reportedKeys, 24);
  assert.equal(agg.unreportedLt16, 8);
  assert.equal(agg.bucket16to24, 8);
  assert.equal(agg.ge32Count, 16);
  assert.equal(agg.ge32Pct, 50);
  assert.equal(agg.maxDurationMs, 32);
  assert.equal(agg.medianProcessingMs, 6);
  assert.equal(agg.rafMedianMs, 16);
  assert.equal(agg.rafMaxMs, 22);
  assert.equal(agg.loafCount, 1);
  assert.equal(agg.maxLoafMs, 75);
  assert.equal(agg.totalBlockingMs, 20);
});

test('attachCdpSession sends expected CPU and network emulation commands', async () => {
  const calls = [];
  let detached = false;
  const fakePage = {
    context() {
      return {
        async newCDPSession() {
          return {
            async send(method, params) {
              calls.push({ method, params });
            },
            async detach() {
              detached = true;
            },
          };
        },
      };
    },
  };

  const noop = await attachCdpSession(fakePage, { cpuThrottle: 1, netProfile: 'loopback' });
  assert.deepEqual(calls, []);
  await noop.detach();
  assert.equal(detached, true);

  detached = false;
  const throttled = await attachCdpSession(fakePage, { cpuThrottle: 4, netProfile: 'realistic' });
  assert.deepEqual(calls, [
    { method: 'Emulation.setCPUThrottlingRate', params: { rate: 4 } },
    { method: 'Network.enable', params: undefined },
    { method: 'Network.emulateNetworkConditions', params: { ...NET_PROFILES.realistic } },
  ]);
  await throttled.detach();
  assert.equal(detached, true);
});
