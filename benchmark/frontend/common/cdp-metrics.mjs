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
  if (rate !== 1) await cdp.send('Emulation.setCPUThrottlingRate', { rate });
  if (profile !== 'loopback') {
    await cdp.send('Network.enable');
    await cdp.send('Network.emulateNetworkConditions', { ...NET_PROFILES[profile] });
  }
  return {
    cdp,
    cpuThrottle: rate,
    netProfile: profile,
    detach: () => cdp.detach().catch(() => {}),
  };
}

// Runs inside the page via page.addInitScript. Captures keydown Event Timing
// (durationThreshold=16), input->rAF latency, and native LoAF blockingDuration.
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

  const pushEvents = (entries) => {
    for (const e of entries) {
      if (e.name !== 'keydown') continue;
      keydownEntries.push({
        startTime: e.startTime,
        duration: e.duration,
        processingMs: Math.max(0, e.processingEnd - e.processingStart),
      });
    }
  };
  const pushLoaf = (entries) => {
    for (const e of entries) {
      loafEntries.push({
        startTime: e.startTime,
        duration: e.duration,
        blockingDuration: e.blockingDuration,
      });
    }
  };

  let eventObserver = null;
  if (eventTimingSupported) {
    eventObserver = new PerformanceObserver((list) => pushEvents(list.getEntries()));
    eventObserver.observe({ type: 'event', durationThreshold: 16, buffered: true });
  }
  let loafObserver = null;
  if (loafSupported) {
    loafObserver = new PerformanceObserver((list) => pushLoaf(list.getEntries()));
    loafObserver.observe({ type: 'long-animation-frame', buffered: true });
  }

  // Capture on window runs before React's root delegation so input->rAF
  // covers React state update, commit, and scheduling through the next rAF.
  window.addEventListener(
    'input',
    (event) => {
      const tag = event.target?.tagName;
      if (tag !== 'INPUT' && tag !== 'TEXTAREA') return;
      const startTime = performance.now();
      requestAnimationFrame(() =>
        inputRafSamples.push({ startTime, rafMs: Math.max(0, performance.now() - startTime) }),
      );
    },
    true,
  );

  window.__benchCdpMetrics = {
    startWindow: () => performance.now(),
    collectWindow(startTime, endTime = performance.now()) {
      if (eventObserver) pushEvents(eventObserver.takeRecords());
      if (loafObserver) pushLoaf(loafObserver.takeRecords());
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

const median = (values) => {
  if (!values.length) return null;
  const s = values.toSorted((a, b) => a - b);
  return (s[(s.length - 1) >> 1] + s[s.length >> 1]) / 2;
};

const nonNeg = (value, label) => {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) {
    throw new Error(`Invalid ${label}: ${value}`);
  }
  return value;
};

// Normalize Event Timing keydown buckets against totalKeys (never compute P95
// over reported >=16ms entries alone or mislabel single keydown duration as INP).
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
  const procValues = [];
  for (const e of keydownEntries) {
    const duration = nonNeg(e?.duration, 'keydown duration');
    const proc =
      e?.processingMs !== undefined
        ? nonNeg(e.processingMs, 'keydown processingMs')
        : nonNeg(Math.max(0, e?.processingEnd - e?.processingStart), 'keydown processingMs');
    if (duration >= 32) ge32Count += 1;
    else if (duration >= 16) bucket16to24 += 1;
    if (maxDurationMs === null || duration > maxDurationMs) maxDurationMs = duration;
    procValues.push(proc);
  }

  const rafValues = inputRafSamples.map((s) =>
    nonNeg(typeof s === 'number' ? s : s?.rafMs, 'input->rAF'),
  );
  let maxLoafMs = 0;
  let totalBlockingMs = 0;
  for (const e of loafEntries) {
    const duration = nonNeg(e?.duration, 'LoAF duration');
    if (duration > maxLoafMs) maxLoafMs = duration;
    totalBlockingMs += nonNeg(e?.blockingDuration, 'LoAF blockingDuration');
  }

  return {
    totalKeys,
    reportedKeys: keydownEntries.length,
    unreportedLt16: totalKeys - keydownEntries.length,
    bucket16to24,
    ge32Count,
    maxDurationMs,
    medianProcessingMs: median(procValues),
    rafSamples: rafValues.length,
    rafMedianMs: median(rafValues),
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
  let unreportedLt16 = 0;
  let bucket16to24 = 0;
  let ge32Count = 0;
  let maxDurationMs = null;
  let rafMaxMs = null;
  let loafCount = 0;
  let maxLoafMs = 0;
  let totalBlockingMs = 0;
  const procMedians = [];
  const rafMedians = [];

  for (const s of samples) {
    if (!s || !Number.isSafeInteger(s.totalKeys) || s.totalKeys < 1) {
      throw new Error('Invalid typing sample');
    }
    const u = nonNeg(s.unreportedLt16, 'unreportedLt16');
    const b = nonNeg(s.bucket16to24, 'bucket16to24');
    const g = nonNeg(s.ge32Count, 'ge32Count');
    if (
      !Number.isSafeInteger(u) ||
      !Number.isSafeInteger(b) ||
      !Number.isSafeInteger(g) ||
      u + b + g > s.totalKeys
    ) {
      throw new Error('Invalid typing bucket counts');
    }
    totalKeys += s.totalKeys;
    unreportedLt16 += u;
    bucket16to24 += b;
    ge32Count += g;
    if (s.maxDurationMs !== null) {
      const v = nonNeg(s.maxDurationMs, 'maxDurationMs');
      if (maxDurationMs === null || v > maxDurationMs) maxDurationMs = v;
    }
    if (s.medianProcessingMs !== null) procMedians.push(nonNeg(s.medianProcessingMs, 'medianProcessingMs'));
    if (s.rafMedianMs !== null) rafMedians.push(nonNeg(s.rafMedianMs, 'rafMedianMs'));
    if (s.rafMaxMs !== null) {
      const v = nonNeg(s.rafMaxMs, 'rafMaxMs');
      if (rafMaxMs === null || v > rafMaxMs) rafMaxMs = v;
    }
    const lc = nonNeg(s.loafCount, 'loafCount');
    if (!Number.isSafeInteger(lc)) throw new Error('Invalid loafCount');
    loafCount += lc;
    maxLoafMs = Math.max(maxLoafMs, nonNeg(s.maxLoafMs, 'maxLoafMs'));
    totalBlockingMs += nonNeg(s.totalBlockingMs, 'totalBlockingMs');
  }

  return {
    totalKeys,
    reportedKeys: totalKeys - unreportedLt16,
    unreportedLt16,
    bucket16to24,
    ge32Count,
    ge32Pct: (ge32Count / totalKeys) * 100,
    maxDurationMs,
    medianProcessingMs: median(procMedians),
    rafMedianMs: median(rafMedians),
    rafMaxMs,
    loafCount,
    maxLoafMs,
    totalBlockingMs,
  };
}
