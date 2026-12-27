export const NET_PROFILES = Object.freeze({
  loopback: Object.freeze({
    offline: false,
    latency: 0,
    downloadThroughput: -1,
    uploadThroughput: -1,
  }),
  realistic: Object.freeze({
    offline: false,
    latency: 40,
    downloadThroughput: (20 * 1_000_000) / 8,
    uploadThroughput: (10 * 1_000_000) / 8,
  }),
});

export function parseCpuThrottle(raw, defaultValue = 1) {
  if (raw === undefined) return defaultValue;
  const text = String(raw).trim();
  const rate = Number(text);
  if (!text || !Number.isFinite(rate) || rate < 1) {
    throw new Error('--cpu-throttle must be a finite number >= 1');
  }
  return rate;
}

export function parseNetProfile(raw = 'loopback') {
  if (!Object.hasOwn(NET_PROFILES, raw)) {
    throw new Error(`--net-profile must be one of: ${Object.keys(NET_PROFILES).join(', ')}`);
  }
  return raw;
}

export async function attachCdpSession(page, { cpuThrottle = 1, netProfile = 'loopback' } = {}) {
  const rate = parseCpuThrottle(cpuThrottle, 1);
  const profile = parseNetProfile(netProfile);
  const cdp = await page.context().newCDPSession(page);
  if (rate !== 1) {
    await cdp.send('Emulation.setCPUThrottlingRate', { rate });
  }
  if (profile !== 'loopback') {
    await cdp.send('Network.enable');
    await cdp.send('Network.emulateNetworkConditions', { ...NET_PROFILES[profile] });
  }
  return {
    cdp,
    cpuThrottle: rate,
    netProfile: profile,
    async detach() {
      await cdp.detach().catch(() => {});
    },
  };
}

// Runs inside the page before application scripts via page.addInitScript.
// Captures keydown Event Timing (durationThreshold=16), input->rAF latency,
// and native Long Animation Frames (LoAF) using entry.blockingDuration.
export function browserMetricsInitScript() {
  if (window.__benchCdpMetrics) return;
  const keydownEntries = [];
  const inputRafSamples = [];
  const loafEntries = [];

  const supported =
    typeof PerformanceObserver !== 'undefined' && Array.isArray(PerformanceObserver.supportedEntryTypes)
      ? PerformanceObserver.supportedEntryTypes
      : [];
  const eventTimingSupported = supported.includes('event');
  const loafSupported = supported.includes('long-animation-frame');

  let eventObserver = null;
  let loafObserver = null;

  function recordEventList(entries) {
    for (const entry of entries) {
      if (entry.name !== 'keydown') continue;
      keydownEntries.push({
        startTime: entry.startTime,
        duration: entry.duration,
        processingStart: entry.processingStart,
        processingEnd: entry.processingEnd,
        processingMs: Math.max(0, entry.processingEnd - entry.processingStart),
        interactionId: entry.interactionId ?? 0,
      });
    }
  }

  function recordLoafList(entries) {
    for (const entry of entries) {
      loafEntries.push({
        startTime: entry.startTime,
        duration: entry.duration,
        blockingDuration: entry.blockingDuration,
      });
    }
  }

  if (eventTimingSupported) {
    eventObserver = new PerformanceObserver((list) => recordEventList(list.getEntries()));
    eventObserver.observe({ type: 'event', durationThreshold: 16, buffered: true });
  }

  if (loafSupported) {
    loafObserver = new PerformanceObserver((list) => recordLoafList(list.getEntries()));
    loafObserver.observe({ type: 'long-animation-frame', buffered: true });
  }

  // Capture phase on window runs before React's root delegation so input->rAF
  // covers React state update, commit, and scheduling through the next rAF.
  window.addEventListener(
    'input',
    (event) => {
      const tag = event.target?.tagName;
      if (tag !== 'INPUT' && tag !== 'TEXTAREA') return;
      const startTime = performance.now();
      requestAnimationFrame(() => {
        inputRafSamples.push({
          startTime,
          rafMs: Math.max(0, performance.now() - startTime),
        });
      });
    },
    true,
  );

  window.__benchCdpMetrics = {
    startWindow() {
      return performance.now();
    },
    collectWindow(startTime, endTime = performance.now()) {
      if (eventObserver) recordEventList(eventObserver.takeRecords());
      if (loafObserver) recordLoafList(loafObserver.takeRecords());
      const inRange = (item) => item.startTime >= startTime && item.startTime <= endTime;
      return {
        eventTimingSupported,
        loafSupported,
        keydownEntries: keydownEntries.filter(inRange),
        inputRafSamples: inputRafSamples.filter(inRange),
        loafEntries: loafEntries.filter(inRange),
      };
    },
  };
}

function midpointMedian(values) {
  const sorted = values.toSorted((a, b) => a - b);
  const n = sorted.length;
  if (!n) return null;
  return (sorted[(n - 1) >> 1] + sorted[n >> 1]) / 2;
}

function assertNonNegativeFinite(value, label) {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) {
    throw new Error(`Invalid ${label}: ${value}`);
  }
  return value;
}

// Normalize Event Timing keydown entries against the TOTAL dispatched key count
// (never compute P95 over reported >=16ms entries alone, and never mislabel
// single keydown duration as page-level INP).
export function summarizeTypingMetrics({
  totalKeys,
  keydownEntries = [],
  inputRafSamples = [],
  loafEntries = [],
}) {
  if (!Number.isSafeInteger(totalKeys) || totalKeys < 1) {
    throw new Error(`totalKeys must be a positive integer, got ${totalKeys}`);
  }
  if (!Array.isArray(keydownEntries) || !Array.isArray(inputRafSamples) || !Array.isArray(loafEntries)) {
    throw new Error('Typing metric inputs must be arrays');
  }
  if (keydownEntries.length > totalKeys) {
    throw new Error(
      `Observed ${keydownEntries.length} keydown Event Timing entries for only ${totalKeys} dispatched keys`,
    );
  }

  let bucket16to24 = 0;
  let ge32Count = 0;
  let maxDurationMs = null;
  const processingValues = [];

  for (const entry of keydownEntries) {
    const duration = assertNonNegativeFinite(entry?.duration, 'keydown duration');
    const processingMs =
      entry?.processingMs !== undefined
        ? assertNonNegativeFinite(entry.processingMs, 'keydown processingMs')
        : assertNonNegativeFinite(
            Math.max(0, entry?.processingEnd - entry?.processingStart),
            'keydown processingMs',
          );
    if (duration >= 32) ge32Count += 1;
    else if (duration >= 16) bucket16to24 += 1;
    if (maxDurationMs === null || duration > maxDurationMs) maxDurationMs = duration;
    processingValues.push(processingMs);
  }

  const rafValues = inputRafSamples.map((sample) =>
    assertNonNegativeFinite(typeof sample === 'number' ? sample : sample?.rafMs, 'input->rAF'),
  );

  let maxLoafMs = 0;
  let totalBlockingMs = 0;
  for (const entry of loafEntries) {
    const duration = assertNonNegativeFinite(entry?.duration, 'LoAF duration');
    const blockingDuration = assertNonNegativeFinite(
      entry?.blockingDuration,
      'LoAF blockingDuration',
    );
    if (duration > maxLoafMs) maxLoafMs = duration;
    totalBlockingMs += blockingDuration;
  }

  const reportedKeys = keydownEntries.length;
  const unreportedLt16 = totalKeys - reportedKeys;

  return {
    totalKeys,
    reportedKeys,
    unreportedLt16,
    bucket16to24,
    ge32Count,
    maxDurationMs,
    medianProcessingMs: midpointMedian(processingValues),
    rafSamples: rafValues.length,
    rafMedianMs: midpointMedian(rafValues),
    rafMaxMs: rafValues.length ? Math.max(...rafValues) : null,
    loafCount: loafEntries.length,
    maxLoafMs,
    totalBlockingMs,
  };
}

export function aggregateTypingSamples(samples) {
  if (!Array.isArray(samples) || !samples.length) {
    throw new Error('aggregateTypingSamples requires at least one sample');
  }
  let totalKeys = 0;
  let reportedKeys = 0;
  let unreportedLt16 = 0;
  let bucket16to24 = 0;
  let ge32Count = 0;
  let maxDurationMs = null;
  const processingMedians = [];
  const rafMedians = [];
  let rafMaxMs = null;
  let loafCount = 0;
  let maxLoafMs = 0;
  let totalBlockingMs = 0;

  for (const sample of samples) {
    if (!sample || typeof sample !== 'object') throw new Error('Invalid typing sample');
    if (!Number.isSafeInteger(sample.totalKeys) || sample.totalKeys < 1) {
      throw new Error('Invalid typing sample totalKeys');
    }
    const sampleUnreported = assertNonNegativeFinite(sample.unreportedLt16, 'unreportedLt16');
    const sample16to24 = assertNonNegativeFinite(sample.bucket16to24, 'bucket16to24');
    const sampleGe32 = assertNonNegativeFinite(sample.ge32Count, 'ge32Count');
    if (
      !Number.isSafeInteger(sampleUnreported) ||
      !Number.isSafeInteger(sample16to24) ||
      !Number.isSafeInteger(sampleGe32) ||
      sampleUnreported + sample16to24 + sampleGe32 > sample.totalKeys
    ) {
      throw new Error('Invalid typing bucket counts');
    }
    totalKeys += sample.totalKeys;
    reportedKeys += sample.totalKeys - sampleUnreported;
    unreportedLt16 += sampleUnreported;
    bucket16to24 += sample16to24;
    ge32Count += sampleGe32;

    if (sample.maxDurationMs !== null) {
      const value = assertNonNegativeFinite(sample.maxDurationMs, 'maxDurationMs');
      if (maxDurationMs === null || value > maxDurationMs) maxDurationMs = value;
    }
    if (sample.medianProcessingMs !== null) {
      processingMedians.push(
        assertNonNegativeFinite(sample.medianProcessingMs, 'medianProcessingMs'),
      );
    }
    if (sample.rafMedianMs !== null) {
      rafMedians.push(assertNonNegativeFinite(sample.rafMedianMs, 'rafMedianMs'));
    }
    if (sample.rafMaxMs !== null) {
      const value = assertNonNegativeFinite(sample.rafMaxMs, 'rafMaxMs');
      if (rafMaxMs === null || value > rafMaxMs) rafMaxMs = value;
    }
    const sampleLoafCount = assertNonNegativeFinite(sample.loafCount, 'loafCount');
    if (!Number.isSafeInteger(sampleLoafCount)) throw new Error('Invalid loafCount');
    loafCount += sampleLoafCount;
    const sampleMaxLoaf = assertNonNegativeFinite(sample.maxLoafMs, 'maxLoafMs');
    if (sampleMaxLoaf > maxLoafMs) maxLoafMs = sampleMaxLoaf;
    totalBlockingMs += assertNonNegativeFinite(sample.totalBlockingMs, 'totalBlockingMs');
  }

  return {
    totalKeys,
    reportedKeys,
    unreportedLt16,
    bucket16to24,
    ge32Count,
    ge32Pct: (ge32Count / totalKeys) * 100,
    maxDurationMs,
    medianProcessingMs: midpointMedian(processingMedians),
    rafMedianMs: midpointMedian(rafMedians),
    rafMaxMs,
    loafCount,
    maxLoafMs,
    totalBlockingMs,
  };
}
