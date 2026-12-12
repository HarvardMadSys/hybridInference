import { describe, expect, it } from 'vitest';

import {
  bucketTokens,
  deployFromHash,
  deploySummaries,
  filterDash,
  filterHist,
  historyRows,
  grainAccess,
  grainFromSearch,
  hoursFromSearch,
  kpisFromHist,
  meanTtft,
  parseIndexes,
  preferLive,
  prefillDecodeTps,
  resolveDeploy,
  servedTotals,
  viewFleet,
  NO_HISTORY,
} from './model';
import { dashboard, engine, history } from './testFixtures';

describe('the address', () => {
  it('reads one of the ranges, or any span from 15 minutes to 7 days, else 2 hours', () => {
    expect(grainFromSearch('')).toBeNull();
    expect(grainFromSearch('?grain=1')).toBe(1);
    expect(grainFromSearch('?hours=24&grain=300')).toBe(300);
    for (const bad of ['?grain=auto', '?grain=2', '?grain=0', '?grain=abc', '?grain=']) {
      expect(grainFromSearch(bad), bad).toBeNull();
    }
    // More than 7,200 points a line need the password; more than 86,400 are refused.
    // One-second points are an administrator's, who needs no password.
    expect(grainAccess(2, 1)).toBe('admin');
    expect(grainAccess(24, 1)).toBe('admin');
    expect(grainAccess(168, 1)).toBe('admin');
    expect(grainAccess(2, 1, true)).toBe('open');
    expect(grainAccess(24, 1, true)).toBe('open');
    expect(grainAccess(168, 1, true)).toBe('refused');
    expect(grainAccess(24, 5, true)).toBe('open');
    expect(grainAccess(168, 5, true)).toBe('refused');
    expect(grainAccess(6, 5)).toBe('open');
    expect(grainAccess(24, 5)).toBe('password');
    expect(grainAccess(168, 5)).toBe('refused');
    // Past a day the gateway draws only its 20-minute and hourly averages.
    expect(grainAccess(24, 300)).toBe('open');
    expect(grainAccess(168, 60)).toBe('refused');
    expect(grainAccess(168, 60, true)).toBe('refused');
    expect(grainAccess(168, 300)).toBe('refused');
    expect(grainAccess(30, 300)).toBe('refused');
    expect(grainAccess(48, 1200)).toBe('open');
    expect(grainAccess(168, 3600)).toBe('open');
    expect(hoursFromSearch('')).toBe(2);
    expect(hoursFromSearch('?hours=24')).toBe(24);
    expect(hoursFromSearch('?hours=168')).toBe(168);
    expect(hoursFromSearch('?hours=6')).toBe(6);
    expect(hoursFromSearch('?hours=0.25')).toBe(0.25);
    for (const bad of ['?hours=0.1', '?hours=200', '?hours=abc', '?hours=']) {
      expect(hoursFromSearch(bad), bad).toBe(2);
    }
  });

  it('names a deployment after #, decoded, with the old #fleet meaning none', () => {
    expect(deployFromHash('#chat-model')).toBe('chat-model');
    expect(deployFromHash('#chat%20model')).toBe('chat model');
    expect(deployFromHash('#%E0%A4')).toBe('%E0%A4');
    expect(deployFromHash('#fleet')).toBe('');
    expect(deployFromHash('')).toBe('');
  });
});

describe('the deployments', () => {
  it('parses GPU indexes however the reporter wrote them', () => {
    expect(parseIndexes('0,1')).toEqual([0, 1]);
    expect(parseIndexes('2 3')).toEqual([2, 3]);
    expect(parseIndexes([4, '5'])).toEqual([4, 5]);
    expect(parseIndexes(null)).toEqual([]);
    expect(parseIndexes('')).toEqual([]);
  });

  it('keeps one tab per name, in the snapshot’s order, following the one still reporting', () => {
    const data = dashboard();
    expect(preferLive(data.sglang).map((s) => [s.name, s.id])).toEqual([
      ['chat-model', 'node-a-chat'],
      ['code-model', 'node-a-code'],
      ['embed-model', 'node-b-embed'],
    ]);
    // An offline row listed first gives way to the live one, keeping its place.
    const reordered = [...data.sglang].reverse();
    expect(preferLive(reordered).map((s) => s.id)).toEqual([
      'node-a-chat',
      'node-b-embed',
      'node-a-code',
    ]);
  });

  it('shows the deployment the address names, else the first tab', () => {
    const data = dashboard();
    expect(resolveDeploy(data, 'code-model')).toBe('code-model');
    expect(resolveDeploy(data, 'node-b-embed')).toBe('node-b-embed');
    expect(resolveDeploy(data, 'gone-model')).toBe('chat-model');
    expect(resolveDeploy(data, '')).toBe('chat-model');
    expect(resolveDeploy({ ...data, sglang: [] }, 'chat-model')).toBe('');
  });
});

describe('a deployment’s view', () => {
  it('takes its node, its GPUs, itself and its requests, and recomputes the figures', () => {
    const view = filterDash(dashboard(), 'code-model');
    expect(view.nodes.map((n) => n.id)).toEqual(['node-a']);
    expect(view.gpus.map((g) => g.id)).toEqual(['node-a:2', 'node-a:3']);
    expect(view.sglang.map((s) => s.id)).toEqual(['node-a-code']);
    expect(view.requests.map((r) => r.server_id)).toEqual(['node-a-code']);
    expect(view.request_shape.servers.map((s) => s.server_id)).toEqual(['node-a-code']);
    expect(view.request_shape.window_ms).toBe(3_600_000);
    expect(view.kpis.gpus).toBe(2);
    expect(view.kpis.queue_reqs).toBe(9);
    expect(view.kpis.avg_utilization_pct).toBe(52.5);
    expect(view.kpis.memory_total_mb).toBe(160_000);
  });

  it('is the whole snapshot when no deployment is chosen', () => {
    const data = dashboard();
    const view = filterDash(data, '');
    expect(view.gpus).toHaveLength(6);
    expect(view.kpis).toBe(data.kpis);
    expect(view.request_shape.servers).toHaveLength(2);
  });

  it('takes the history rows of the same node, GPUs and engine', () => {
    const data = dashboard();
    const rows = filterHist(historyRows(history()), data, 'embed-model');
    expect(new Set(rows.gpu.map((r) => r.gpu_id))).toEqual(new Set(['node-b:0']));
    expect(new Set(rows.sglang.map((r) => r.server_id))).toEqual(new Set(['node-b-embed']));
    expect(new Set(rows.cpu.map((r) => r.node_id))).toEqual(new Set(['node-b']));
    expect(filterHist(historyRows(history()), data, 'gone-model')).toEqual(NO_HISTORY);
    expect(historyRows(null)).toEqual(NO_HISTORY);
  });

  it('sums what its engines served', () => {
    const totals = servedTotals(filterDash(dashboard(), 'code-model'));
    expect(totals.hour).toEqual({
      reqs: 20,
      cache_tokens: 20_000,
      prefill_tokens: 6_000,
      decode_tokens: 2_000,
    });
    expect(totals.day.reqs).toBe(480);
  });
});

describe('the figures', () => {
  it('rates the view offline, degraded, busy or healthy', () => {
    const data = dashboard();
    const view = filterDash(data, 'chat-model');
    expect(viewFleet(view)).toBe('healthy');
    expect(viewFleet({ ...view, kpis: { ...view.kpis, queue_reqs: 201 } })).toBe('busy');
    expect(viewFleet({ ...view, kpis: { ...view.kpis, avg_utilization_pct: 81 } })).toBe('busy');
    expect(viewFleet({ ...view, kpis: { ...view.kpis, queue_reqs: 1501 } })).toBe('degraded');
    expect(
      viewFleet({ ...view, gpus: view.gpus.map((g, i) => (i ? g : { ...g, status: 'degraded' })) }),
    ).toBe('degraded');
    expect(viewFleet({ ...view, gpus: view.gpus.map((g) => ({ ...g, status: 'offline' })) })).toBe(
      'offline',
    );
  });

  it('averages the range’s history, leaving idle cache-hit points out', () => {
    const data = dashboard();
    const view = filterDash(data, 'chat-model');
    const k = kpisFromHist(view, filterHist(historyRows(history()), data, 'chat-model'));
    expect(k.averaged).toBe(true);
    expect(k.avg_utilization_pct).toBe(50);
    expect(k.running_reqs).toBe(11);
    expect(k.queue_reqs).toBe(2);
    expect(k.cache_hit_rate).toBe(0.6);
    expect(k.memory_used_mb).toBe(0.7 * 160_000);
    expect(k.ram_used_mb).toBe(600_000);
  });

  it('falls back to the snapshot without history', () => {
    const view = filterDash(dashboard(), 'chat-model');
    const k = kpisFromHist(view, NO_HISTORY);
    expect(k.averaged).toBe(false);
    expect(k.queue_reqs).toBe(3);
    expect(k.cache_hit_rate).toBe(0.6);
  });

  it('adds prompt and generated tokens, or has none', () => {
    expect(prefillDecodeTps(engine('x', 'x', 'node-a', '0'))).toBe(6_000);
    expect(prefillDecodeTps({ prefill_tps: '5', gen_throughput: null })).toBe(5);
    expect(prefillDecodeTps({})).toBeNull();
  });
});

describe('the overview', () => {
  it("adds up a bucket's cached, computed and generated tokens", () => {
    expect(bucketTokens({ reqs: 9, cache_tokens: 100, prefill_tokens: 20, decode_tokens: 3 })).toBe(
      123,
    );
    expect(bucketTokens(undefined)).toBe(0);
  });

  it('sums up each deployment for its card, in tab order', () => {
    const data = dashboard();
    // A second live replica of chat-model on node-b, which served too.
    data.sglang.push(engine('node-b-chat-2', 'chat-model', 'node-b', '1', { req_per_min: 10 }));
    data.served.servers.push({
      id: 'node-b-chat-2',
      name: 'chat-model',
      hour: { reqs: 1, cache_tokens: 0, prefill_tokens: 0, decode_tokens: 0 },
      day: { reqs: 1, cache_tokens: 4_000, prefill_tokens: 0, decode_tokens: 0 },
    });
    const [chat, code, embed] = deploySummaries(data);
    expect(chat).toEqual({
      key: 'chat-model',
      model: 'chat-model-instruct',
      engine: 'sglang',
      status: 'online',
      host: 'node-a',
      gpus: 2,
      gpuName: 'Example 80GB',
      // Every engine under the name counts: 336K + 4K.
      tokensDay: 340_000,
      // Without history, the live engines' last readings, not the offline row's.
      reqPerMin: 40,
      ttftS: 0.5,
      averaged: false,
    });
    expect(code).toMatchObject({ key: 'code-model', engine: 'vllm', model: 'code-model-32b' });
    expect(embed).toMatchObject({ key: 'embed-model', gpus: 1, host: 'node-b' });
  });

  it("averages each card's rates over the history's range, not the engines' last second", () => {
    const data = dashboard();
    // The snapshot holds one second: one request finished in it, so 60 a minute.
    data.sglang = data.sglang.map((s) =>
      s.id === 'node-a-chat' ? { ...s, req_per_min: 60, ttft_avg_s: null } : s,
    );
    // The same deployment on a second engine, reporting at the same times.
    data.sglang.push(engine('node-b-chat-2', 'chat-model', 'node-b', '1'));
    const hist = historyRows(history());
    const row = (id: string, ts: number, rpm: number | null, ttft: number | null) => ({
      ...hist.sglang[0],
      server_id: id,
      ts,
      req_per_min: rpm,
      ttft_avg_s: ttft,
    });
    const [t0, t1, t2] = [...new Set(hist.sglang.map((r) => r.ts))];
    hist.sglang = [
      row('node-a-chat', t0, 30, 0.4),
      row('node-a-chat', t1, 0, null),
      row('node-a-chat', t2, 12, 0.8),
      row('node-b-chat-2', t1, 6, 0.6),
      row('node-b-chat-2', t2, 6, null),
      // Nothing asked of it over the range: no requests, no TTFT.
      row('node-a-code', t0, 0, null),
      row('node-a-code', t2, 0, null),
    ];
    const cards = deploySummaries(data, hist);
    const chat = cards.find((s) => s.key === 'chat-model');
    // The engines' rates at each time add up, (30 + 6 + 18) / 3; the TTFT is
    // the mean of the points that have one, all weighing the same while the
    // rows carry no count of the seconds behind them.
    expect(chat).toMatchObject({ reqPerMin: 18, averaged: true });
    expect(chat?.ttftS).toBeCloseTo(0.6);
    expect(cards.find((s) => s.key === 'code-model')).toMatchObject({
      reqPerMin: 0,
      ttftS: null,
      averaged: true,
    });
    // A deployment the history has no rows for keeps its last reading.
    expect(cards.find((s) => s.key === 'embed-model')).toMatchObject({
      reqPerMin: 30,
      ttftS: 0.5,
      averaged: false,
    });
  });

  it("weighs each point's TTFT by the requests that began answering in it", () => {
    const data = dashboard();
    const hist = historyRows(history());
    const [t0, t1, t2] = [...new Set(hist.sglang.map((r) => r.ts))];
    const row = (ts: number, ttft: number | null, n: number) => ({
      ...hist.sglang[0],
      server_id: 'node-a-chat',
      ts,
      ttft_avg_s: ttft,
      ttft_n: n,
    });
    // A busy minute of fast answers, a quiet one with a single slow prompt and
    // one in which nothing began answering.
    hist.sglang = [row(t0, 0.2, 30), row(t1, 20, 1), row(t2, null, 0)];
    const chat = deploySummaries(data, hist).find((s) => s.key === 'chat-model');
    // (30 × 0.2 + 1 × 20) / 31, where the points' plain mean would be 10.1.
    expect(chat?.ttftS).toBeCloseTo(26 / 31);
    const k = kpisFromHist(filterDash(data, 'chat-model'), { ...hist, gpu: [], cpu: [] });
    expect(k.ttft_avg_s).toBeCloseTo(26 / 31);
  });

  it('weighs every TTFT point the same while one has no count', () => {
    const rows = [
      { ts: 0, ttft_avg_s: 0.2, ttft_n: 30 },
      // A rollup written before there was a count.
      { ts: 1, ttft_avg_s: 20, ttft_n: null },
    ];
    expect(meanTtft(rows)).toBeCloseTo(10.1);
    expect(meanTtft([{ ts: 0, ttft_avg_s: null, ttft_n: 0 }])).toBeNull();
    expect(meanTtft([])).toBeNull();
  });

  it('reports no rates for a deployment with no live engine', () => {
    const data = dashboard();
    data.sglang = data.sglang.map((s) =>
      s.id === 'node-b-embed' ? { ...s, status: 'idle' as const } : s,
    );
    const embed = deploySummaries(data).find((s) => s.key === 'embed-model');
    expect(embed).toMatchObject({ status: 'idle', reqPerMin: null, ttftS: null });
    // What it served while it ran still counts.
    expect(embed?.tokensDay).toBe(1_008_000);
  });
});
