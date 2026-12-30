import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { setAccessToken } from '../client';
import { exportOpenInfra, getOpenInfraDashboard, getOpenInfraHistory } from '../openinfra';

const fetchMock = vi.fn();

function makeStorage(): Pick<Storage, 'getItem' | 'setItem' | 'removeItem' | 'clear'> {
  const store = new Map<string, string>();
  return {
    getItem: (key: string) => store.get(key) ?? null,
    setItem: (key: string, value: string) => {
      store.set(key, String(value));
    },
    removeItem: (key: string) => {
      store.delete(key);
    },
    clear: () => {
      store.clear();
    },
  };
}

function json(body: unknown, status = 200, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json', ...headers },
  });
}

// A JWT-shaped token that won't expire during the run, so no refresh happens.
function makeFakeToken(): string {
  const header = btoa(JSON.stringify({ alg: 'HS256', typ: 'JWT' }));
  const payload = btoa(JSON.stringify({ exp: Math.floor(Date.now() / 1000) + 3600 }));
  return `${header}.${payload}.sig`;
}

const DASHBOARD = {
  generated_at: 1_790_000_000_000,
  fleet: 'healthy',
  kpis: {},
  nodes: [],
  gpus: [],
  sglang: [],
  served: { hour: {}, day: {}, servers: [] },
  requests: [],
};
const HISTORY = { generated_at: 1_790_000_000_000, grain_ms: 60_000, gpu: [], sglang: [], cpu: [] };

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal('fetch', fetchMock);
  vi.stubGlobal('sessionStorage', makeStorage());
});

afterEach(() => {
  setAccessToken(null);
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('getOpenInfraDashboard', () => {
  it('reads the public snapshot without credentials', async () => {
    fetchMock.mockResolvedValueOnce(json(DASHBOARD));

    expect(await getOpenInfraDashboard()).toEqual({ status: 'ok', data: DASHBOARD });
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toMatch(/\/public-openinfra$/);
    expect(new Headers(init.headers).get('Authorization')).toBeNull();
    expect(init.credentials).toBeUndefined();
  });

  it('gives up on a request that never answers', async () => {
    const timeout = new AbortController();
    vi.spyOn(AbortSignal, 'timeout').mockReturnValue(timeout.signal);
    fetchMock.mockImplementation(
      (_url: string, init: RequestInit) =>
        new Promise((_resolve, reject) => {
          init.signal?.addEventListener('abort', () => reject(new Error('timed out')));
        }),
    );
    setAccessToken(makeFakeToken());
    const reads = [
      getOpenInfraDashboard(),
      getOpenInfraHistory(2),
      getOpenInfraHistory(2, { grain: 5 }),
      getOpenInfraHistory(2, { grain: 1, admin: true }),
    ];
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(reads.length));
    timeout.abort();
    expect(await Promise.all(reads)).toEqual(reads.map(() => ({ status: 'error' })));
  });

  it('is unavailable when the deployment does not publish the page', async () => {
    fetchMock.mockResolvedValueOnce(json({ detail: 'Not Found' }, 404));
    expect(await getOpenInfraDashboard()).toEqual({ status: 'unavailable' });
  });

  it('is an error for any other failure, a refused connection or a document of another shape', async () => {
    fetchMock.mockResolvedValueOnce(json({ detail: 'down' }, 503));
    expect(await getOpenInfraDashboard()).toEqual({ status: 'error' });

    fetchMock.mockRejectedValueOnce(new TypeError('Failed to fetch'));
    expect(await getOpenInfraDashboard()).toEqual({ status: 'error' });

    fetchMock.mockResolvedValueOnce(json({ ...DASHBOARD, sglang: null }));
    expect(await getOpenInfraDashboard()).toEqual({ status: 'error' });
  });
});

describe('getOpenInfraHistory', () => {
  it('has the same three outcomes as the snapshot', async () => {
    fetchMock.mockResolvedValueOnce(json({ detail: 'Not Found' }, 404));
    expect(await getOpenInfraHistory(2)).toEqual({ status: 'unavailable' });

    fetchMock.mockResolvedValueOnce(json({ grain_ms: 60_000 }));
    expect(await getOpenInfraHistory(2)).toEqual({ status: 'error' });
  });

  it('asks for a chosen granularity in seconds, with the password when it has one', async () => {
    fetchMock.mockResolvedValueOnce(json(HISTORY));
    expect(await getOpenInfraHistory(2, { grain: 5 })).toEqual({ status: 'ok', data: HISTORY });
    const [url, init] = fetchMock.mock.calls[0];
    expect(new URL(String(url), 'http://console.test').searchParams.get('grain')).toBe('5');
    expect(init.headers['X-OpenInfra-Password']).toBeUndefined();

    fetchMock.mockResolvedValueOnce(json(HISTORY));
    await getOpenInfraHistory(24, { grain: 5, password: 'secret' });
    expect(fetchMock.mock.calls[1][1].headers['X-OpenInfra-Password']).toBe('secret');
  });

  it('reads an administrator’s granularity through the admin API, as the session', async () => {
    setAccessToken(makeFakeToken());
    fetchMock.mockResolvedValueOnce(json(HISTORY));
    expect(await getOpenInfraHistory(24, { grain: 1, admin: true })).toEqual({
      status: 'ok',
      data: HISTORY,
    });
    const [url, init] = fetchMock.mock.calls[0];
    const requested = new URL(String(url), 'http://console.test');
    expect(requested.pathname).toBe('/admin/openinfra/history');
    expect(requested.searchParams.get('hours')).toBe('24');
    expect(requested.searchParams.get('grain')).toBe('1');
    const headers = new Headers(init.headers);
    expect(headers.get('Authorization')).toMatch(/^Bearer /);
    expect(headers.get('X-OpenInfra-Password')).toBeNull();

    // A session that ended, or an account no longer an administrator.
    fetchMock.mockResolvedValueOnce(json({ detail: 'Admin access required.' }, 403));
    expect(await getOpenInfraHistory(24, { grain: 1, admin: true })).toEqual({ status: 'admin' });
    // A 401 is retried after a refresh; one the refresh cannot mend is the same refusal.
    fetchMock.mockResolvedValueOnce(json({ detail: 'Not authenticated' }, 401));
    fetchMock.mockResolvedValueOnce(json({ detail: 'Session expired' }, 401));
    expect(await getOpenInfraHistory(24, { grain: 1, admin: true })).toEqual({ status: 'admin' });

    // Signed in again.
    setAccessToken(makeFakeToken());
    fetchMock.mockResolvedValueOnce(json({ detail: 'No such node has reported.' }, 404));
    expect(await getOpenInfraHistory(24, { grain: 5, admin: true })).toEqual({
      status: 'unavailable',
    });
    fetchMock.mockResolvedValueOnce(json({ detail: 'grain' }, 400));
    expect(await getOpenInfraHistory(48, { grain: 1, admin: true })).toEqual({ status: 'error' });
  });

  it('tells a spacing only an administrator reads from a deployment that has set no password', async () => {
    fetchMock.mockResolvedValueOnce(
      json({ detail: { error: { type: 'openinfra_admin_only', message: 'x' } } }, 403),
    );
    expect(await getOpenInfraHistory(2, { grain: 1 })).toEqual({ status: 'admin' });

    fetchMock.mockResolvedValueOnce(
      json({ detail: { error: { type: 'openinfra_fine_history_off', message: 'x' } } }, 403),
    );
    expect(await getOpenInfraHistory(24, { grain: 5 })).toEqual({ status: 'locked' });
  });

  it('tells a missing or wrong password from a deployment that has set none', async () => {
    fetchMock.mockResolvedValueOnce(json({ detail: {} }, 401));
    expect(await getOpenInfraHistory(24, { grain: 1 })).toEqual({ status: 'password' });

    fetchMock.mockResolvedValueOnce(json({ detail: {} }, 403));
    expect(await getOpenInfraHistory(24, { grain: 1 })).toEqual({ status: 'locked' });

    fetchMock.mockResolvedValueOnce(json({ detail: 'grain' }, 400));
    expect(await getOpenInfraHistory(48, { grain: 1 })).toEqual({ status: 'error' });
  });
});

describe('exportOpenInfra', () => {
  it('downloads as the signed-in session, named as the gateway names it', async () => {
    setAccessToken(makeFakeToken());
    fetchMock.mockResolvedValueOnce(
      json({ days: 7 }, 200, {
        'Content-Disposition': 'attachment; filename="openinfra-export-7d-2026-11-28.json"',
      }),
    );

    const { filename, blob } = await exportOpenInfra(7);

    expect(filename).toBe('openinfra-export-7d-2026-11-28.json');
    expect(JSON.parse(await blob.text())).toEqual({ days: 7 });
    const [url, init] = fetchMock.mock.calls[0];
    const requested = new URL(String(url), 'http://console.test');
    expect(requested.pathname).toBe('/admin/openinfra/export');
    expect(requested.searchParams.get('days')).toBe('7');
    expect(new Headers(init.headers).get('Authorization')).toMatch(/^Bearer /);
    expect(init.credentials).toBe('include');
  });

  it('falls back to a name of its own when the header is hidden', async () => {
    setAccessToken(makeFakeToken());
    fetchMock.mockResolvedValueOnce(json({ days: 30 }));

    expect((await exportOpenInfra(30)).filename).toBe('openinfra-export-30d.json');
  });

  it('asks for the chosen granularity', async () => {
    setAccessToken(makeFakeToken());
    fetchMock.mockResolvedValueOnce(json({ days: 7 }));

    expect((await exportOpenInfra(7, 60)).filename).toBe('openinfra-export-7d-60s.json');
    const requested = new URL(String(fetchMock.mock.calls[0][0]), 'http://console.test');
    expect(requested.searchParams.get('days')).toBe('7');
    expect(requested.searchParams.get('grain')).toBe('60');
  });

  it('throws the gateway’s refusal', async () => {
    setAccessToken(makeFakeToken());
    fetchMock.mockResolvedValueOnce(
      json({ error: { type: 'forbidden', message: 'Admin access required.', code: 403 } }, 403),
    );

    await expect(exportOpenInfra(14)).rejects.toThrow('Admin access required.');
  });
});
