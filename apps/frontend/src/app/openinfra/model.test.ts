import { describe, expect, it } from 'vitest';

import {
  bucketTokens,
  deploySummaries,
  filterDash,
  filterHist,
  historyRows,
  grainAccess,
  grainFromSearch,
  hoursFromSearch,
  kpisFromHist,
  parseIndexes,
  preferLive,
  prefillDecodeTps,
  resolveDeploy,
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
