import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { exportRequests, listRecentRequests } from '../admin';
import { setAccessToken } from '../client';

const fetchMock = vi.fn();
const LINK = '/admin/export/requests/download?token=signed';

// A JWT-shaped token that won't expire during the run, so no refresh happens.
function makeFakeToken(): string {
  const header = btoa(JSON.stringify({ alg: 'HS256', typ: 'JWT' }));
  const payload = btoa(JSON.stringify({ exp: Math.floor(Date.now() / 1000) + 3600 }));
  return `${header}.${payload}.sig`;
}

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

interface FakeAnchor {
  href: string;
  download?: string;
  rel: string;
  click: () => void;
  getAttribute: (name: string) => string | null;
  hasAttribute: (name: string) => boolean;
}

let clicked: FakeAnchor[];

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal('fetch', fetchMock);
  const store = new Map<string, string>();
  vi.stubGlobal('sessionStorage', {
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
  });
  setAccessToken(makeFakeToken());
  clicked = [];
  const children = new Set<FakeAnchor>();
  vi.stubGlobal('document', {
    createElement: (tag: string) => {
      if (tag !== 'a') throw new Error(`unexpected tag ${tag}`);
      const anchor: FakeAnchor = {
        href: '',
        rel: '',
        click() {
          clicked.push(anchor);
        },
        getAttribute(name: string) {
          if (name === 'href') return anchor.href;
          if (name === 'download') return anchor.download ?? null;
          if (name === 'rel') return anchor.rel;
          return null;
        },
        hasAttribute(name: string) {
          return name === 'download' ? anchor.download !== undefined : false;
        },
      };
      return anchor;
    },
    body: {
      appendChild: (node: FakeAnchor) => {
        children.add(node);
        return node;
      },
      removeChild: (node: FakeAnchor) => {
        children.delete(node);
        return node;
      },
    },
    querySelector: (selector: string) => {
      if (selector === 'a[download]') {
        return [...children].find((node) => node.hasAttribute('download')) ?? null;
      }
      return null;
    },
  });
});

afterEach(() => {
  setAccessToken(null);
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('exportRequests', () => {
  it('asks for a download link and hands it to the browser to download', async () => {
    fetchMock.mockResolvedValueOnce(json({ url: LINK, expires_in: 60 }));

    await exportRequests({
      startTime: '2026-09-01T00:00:00.000Z',
      endTime: '2026-11-14T23:59:59.000Z',
      userId: 'SpiritedAwayCN',
      includeContent: true,
    });

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0];
    const requested = new URL(String(url), 'http://console.test');
    expect(requested.pathname).toBe('/admin/export/requests/link');
    expect(init.method).toBe('POST');
    expect(new Headers(init.headers).get('Authorization')).toMatch(/^Bearer /);
    expect(Object.fromEntries(requested.searchParams)).toEqual({
      start_time: '2026-09-01T00:00:00.000Z',
      end_time: '2026-11-14T23:59:59.000Z',
      user_id: 'SpiritedAwayCN',
      include_content: 'true',
    });

    // The browser follows the link itself: one anchor, to the gateway, as a download.
    expect(clicked).toHaveLength(1);
    expect(clicked[0].getAttribute('href')).toMatch(
      /\/admin\/export\/requests\/download\?token=signed$/,
    );
    expect(clicked[0].hasAttribute('download')).toBe(true);
    expect(document.querySelector('a[download]')).toBeNull();
  });

  it('reports why a link was refused and starts no download', async () => {
    fetchMock.mockResolvedValueOnce(json({ detail: 'Admin access required.' }, 403));

    await expect(exportRequests({ startTime: '2026-09-01T00:00:00.000Z' })).rejects.toThrow(
      'Admin access required.',
    );
    expect(clicked).toHaveLength(0);
  });

  it('matches the model exactly only when asked, and only with a model', async () => {
    fetchMock.mockImplementation(async () => json({ url: LINK, expires_in: 60 }));
    const start = '2026-09-01T00:00:00.000Z';

    await exportRequests({ startTime: start, modelId: 'qwen4-35b-a3b', modelExact: true });
    await exportRequests({ startTime: start, modelId: 'qwen4' });
    await exportRequests({ startTime: start, modelExact: true });

    const sent = fetchMock.mock.calls.map(([url]) =>
      Object.fromEntries(new URL(String(url), 'http://console.test').searchParams),
    );
    expect(sent).toEqual([
      { start_time: start, model_id: 'qwen4-35b-a3b', model_exact: 'true' },
      { start_time: start, model_id: 'qwen4' },
      { start_time: start },
    ]);
  });
});

describe('listRecentRequests', () => {
  it('matches the model exactly only when asked, and only with a model', async () => {
    const page = {
      requests: [],
      total: 0,
      limit: 50,
      offset: 0,
      total_exact: true,
      has_more: false,
    };
    fetchMock.mockImplementation(async () => json(page));
    const list = (modelId: string | undefined, modelExact?: boolean) =>
      listRecentRequests(50, 0, undefined, modelId, 'errors', undefined, 7, undefined, false, {
        source: 'batch',
        modelExact,
      });

    await list('qwen4-35b-a3b', true);
    await list('qwen4');
    await list(undefined, true);

    const sent = fetchMock.mock.calls.map(([url]) => {
      const params = new URL(String(url), 'http://console.test').searchParams;
      return [params.get('model_id'), params.get('model_exact'), params.get('source')];
    });
    expect(sent).toEqual([
      ['qwen4-35b-a3b', 'true', 'batch'],
      ['qwen4', null, 'batch'],
      [null, null, 'batch'],
    ]);
  });
});
