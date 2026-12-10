// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

type Client = typeof import('../client');

const API = 'https://console.example';

function token(sub: string, expiresInSeconds: number): string {
  const encode = (value: object) =>
    btoa(JSON.stringify(value)).replace(/=+$/, '').replace(/\+/g, '-').replace(/\//g, '_');
  const exp = Math.floor(Date.now() / 1000) + expiresInSeconds;
  return `${encode({ alg: 'HS256' })}.${encode({ sub, exp })}.signature`;
}

function refreshAnswer(accessToken: string): Response {
  return new Response(JSON.stringify({ access_token: accessToken }), {
    status: 200,
    headers: { 'Content-Type': 'application/json' },
  });
}

let client: Client;
let fetchMock: ReturnType<typeof vi.fn>;
let accountChangedEvents: number;
let authExpiredEvents: number;

function onAccountChanged() {
  accountChangedEvents += 1;
}
function onAuthExpired() {
  authExpiredEvents += 1;
}

beforeEach(async () => {
  // The client keeps its token and its account-change block in module state.
  vi.resetModules();
  client = await import('../client');
  sessionStorage.clear();
  fetchMock = vi.fn();
  vi.stubGlobal('fetch', fetchMock);
  accountChangedEvents = 0;
  authExpiredEvents = 0;
  window.addEventListener(client.ACCOUNT_CHANGED_EVENT, onAccountChanged);
  window.addEventListener(client.AUTH_EXPIRED_EVENT, onAuthExpired);
});

afterEach(() => {
  window.removeEventListener(client.ACCOUNT_CHANGED_EVENT, onAccountChanged);
  window.removeEventListener(client.AUTH_EXPIRED_EVENT, onAuthExpired);
  vi.unstubAllGlobals();
});

function sentAuthorization(call: number): string | null {
  return new Headers(fetchMock.mock.calls[call][1].headers).get('Authorization');
}

describe('refresh after a sign-in in another tab', () => {
  it('installs the refreshed token when it names the account this tab shows', async () => {
    const renewed = token('user-a', 900);
    client.setAccessToken(token('user-a', -60));
    fetchMock.mockResolvedValueOnce(refreshAnswer(renewed));
    fetchMock.mockResolvedValueOnce(new Response('{}'));

    await client.fetchWithAuth(API, '/user/me');

    expect(String(fetchMock.mock.calls[0][0])).toBe(`${API}/auth/refresh`);
    expect(sentAuthorization(1)).toBe(`Bearer ${renewed}`);
    expect(client.getAccessToken()).toBe(renewed);
    expect(accountChangedEvents).toBe(0);
  });

  it('refuses a token for another account and sends nothing as either', async () => {
    client.setAccessToken(token('user-a', -60));
    fetchMock.mockResolvedValueOnce(refreshAnswer(token('user-b', 900)));

    await expect(client.fetchWithAuth(API, '/user/api-keys')).rejects.toMatchObject({
      code: 'ACCOUNT_CHANGED',
    });

    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(accountChangedEvents).toBe(1);
    expect(authExpiredEvents).toBe(0);
    // Dropped, so a reload starts from the account the cookie now holds.
    expect(client.getAccessToken()).toBeNull();
    expect(sessionStorage.getItem('access_token')).toBeNull();

    await expect(client.fetchWithAuth(API, '/user/usage')).rejects.toMatchObject({
      code: 'ACCOUNT_CHANGED',
    });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('refuses it on the retry after a 401 too, rather than reporting an expired session', async () => {
    client.setAccessToken(token('user-a', 900));
    fetchMock.mockResolvedValueOnce(new Response('{}', { status: 401 }));
    fetchMock.mockResolvedValueOnce(refreshAnswer(token('user-b', 900)));

    await expect(client.fetchWithAuth(API, '/user/me')).rejects.toMatchObject({
      code: 'ACCOUNT_CHANGED',
    });

    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(accountChangedEvents).toBe(1);
    expect(authExpiredEvents).toBe(0);
  });

  it('lets a sign-in in this tab lift the block', async () => {
    client.setAccessToken(token('user-a', -60));
    fetchMock.mockResolvedValueOnce(refreshAnswer(token('user-b', 900)));
    await expect(client.fetchWithAuth(API, '/user/me')).rejects.toMatchObject({
      code: 'ACCOUNT_CHANGED',
    });

    const signedIn = token('user-b', 900);
    client.setAccessToken(signedIn);
    fetchMock.mockResolvedValueOnce(new Response('{}'));

    await client.fetchWithAuth(API, '/user/me');

    expect(sentAuthorization(1)).toBe(`Bearer ${signedIn}`);
  });

  it('accepts whichever account the cookie holds when the tab shows none yet', async () => {
    const issued = token('user-b', 900);
    fetchMock.mockResolvedValueOnce(refreshAnswer(issued));
    fetchMock.mockResolvedValueOnce(new Response('{}'));

    await client.fetchWithAuth(API, '/user/me');

    expect(client.getAccessToken()).toBe(issued);
    expect(accountChangedEvents).toBe(0);
  });
});

describe('refresh across tabs', () => {
  it('holds the origin-wide refresh lock while the refresh is in flight', async () => {
    const events: string[] = [];
    const request = vi.fn(async (name: string, run: () => Promise<unknown>) => {
      events.push(`lock ${name}`);
      const result = await run();
      events.push('unlock');
      return result;
    });
    vi.stubGlobal('navigator', { locks: { request } });
    fetchMock.mockImplementationOnce(async () => {
      events.push('refresh');
      return refreshAnswer(token('user-a', 900));
    });
    fetchMock.mockResolvedValueOnce(new Response('{}'));

    await client.fetchWithAuth(API, '/user/me');

    expect(events).toEqual(['lock hybridinference:auth-refresh', 'refresh', 'unlock']);
  });

  it('still refreshes where Web Locks are unavailable', async () => {
    vi.stubGlobal('navigator', {});
    fetchMock.mockResolvedValueOnce(refreshAnswer(token('user-a', 900)));
    fetchMock.mockResolvedValueOnce(new Response('{}'));

    await client.fetchWithAuth(API, '/user/me');

    expect(fetchMock).toHaveBeenCalledTimes(2);
  });
});

// A page running a third-party script -- the analytics counter -- keeps its
// document signed out: whatever the page holds, the script can read.
describe('a document kept signed out', () => {
  let reload: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    reload = vi.fn();
    vi.stubGlobal('location', { ...window.location, reload });
  });

  it('drops the token the tab held from an earlier page', () => {
    client.setAccessToken(token('user-a', 900));

    client.keepDocumentSignedOut();

    expect(client.getAccessToken()).toBeNull();
    expect(sessionStorage.getItem('access_token')).toBeNull();
  });

  // The password to OpenInfra's fine history, kept for the tab by that page.
  it('drops the OpenInfra history password the tab kept as well', () => {
    sessionStorage.setItem('openinfra.history_password', 'shared-secret');

    client.keepDocumentSignedOut();

    expect(sessionStorage.getItem('openinfra.history_password')).toBeNull();
  });

  // A cookie the document request did not carry (SameSite=Strict, arriving
  // from another site) would otherwise be turned into a token right here.
  it('mints no token: a request that needs a session is refused unsent', async () => {
    client.keepDocumentSignedOut();

    await expect(client.fetchWithAuth(API, '/user/me')).rejects.toMatchObject({
      code: 'SESSION_NOT_FOUND',
    });
    await expect(
      client.uploadWithAuth(API, '/user/batch-files', 'body', { expectedUserId: 'user-a' }),
    ).rejects.toMatchObject({ code: 'SESSION_NOT_FOUND' });

    expect(fetchMock).not.toHaveBeenCalled();
    expect(authExpiredEvents).toBe(0);
  });

  it('installs no token: a sign-in answered anyway reloads the page instead', () => {
    client.keepDocumentSignedOut();

    client.setAccessToken(token('user-a', 900));
    client.setAccessToken(token('user-a', 900));

    expect(client.getAccessToken()).toBeNull();
    expect(sessionStorage.getItem('access_token')).toBeNull();
    expect(reload).toHaveBeenCalledOnce();
    expect(client.isDocumentReloading()).toBe(true);
  });

  it('still signs out', () => {
    client.keepDocumentSignedOut();

    client.setAccessToken(null);

    expect(reload).not.toHaveBeenCalled();
  });

  it('is only this document: an ordinary one refreshes as before', async () => {
    fetchMock.mockResolvedValueOnce(refreshAnswer(token('user-a', 900)));
    fetchMock.mockResolvedValueOnce(new Response('{}'));

    await client.fetchWithAuth(API, '/user/me');

    expect(client.isDocumentKeptSignedOut()).toBe(false);
    expect(String(fetchMock.mock.calls[0][0])).toBe(`${API}/auth/refresh`);
  });
});

// Only the server's refusal of the session ends it. A 5xx or a 429 on the
// refresh -- the gateway restarting, its pool busy, a rate limit -- says
// nothing about the session, so the tab keeps it and the request fails with
// an error its caller can retry.
describe('refresh failures that are not a refusal', () => {
  function answer(status: number): Response {
    return new Response(JSON.stringify({ detail: 'busy' }), { status });
  }

  it.each([
    [503, 'SERVICE_UNAVAILABLE'],
    [502, 'SERVICE_UNAVAILABLE'],
    [500, 'SERVER_ERROR'],
    [504, 'TIMEOUT_ERROR'],
    [429, 'RATE_LIMIT_EXCEEDED'],
  ])('keep the session through a %s, failing the request as retryable', async (status, code) => {
    const held = token('user-a', -60);
    client.setAccessToken(held);
    fetchMock.mockResolvedValueOnce(answer(status));

    await expect(client.fetchWithAuth(API, '/user/me')).rejects.toMatchObject({
      code,
      statusCode: status,
    });

    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(client.getAccessToken()).toBe(held);
    expect(sessionStorage.getItem('access_token')).toBe(held);
    expect(authExpiredEvents).toBe(0);
    expect(accountChangedEvents).toBe(0);
  });

  it('keep it after a 401 on the request too', async () => {
    const held = token('user-a', 900);
    client.setAccessToken(held);
    fetchMock.mockResolvedValueOnce(new Response('{}', { status: 401 }));
    fetchMock.mockResolvedValueOnce(answer(503));

    await expect(client.fetchWithAuth(API, '/user/me')).rejects.toMatchObject({
      code: 'SERVICE_UNAVAILABLE',
    });

    expect(client.getAccessToken()).toBe(held);
    expect(authExpiredEvents).toBe(0);
  });

  it('let the next request refresh again, and succeed', async () => {
    client.setAccessToken(token('user-a', -60));
    fetchMock.mockResolvedValueOnce(answer(503));
    await expect(client.fetchWithAuth(API, '/user/me')).rejects.toMatchObject({
      code: 'SERVICE_UNAVAILABLE',
    });

    const renewed = token('user-a', 900);
    fetchMock.mockResolvedValueOnce(refreshAnswer(renewed));
    fetchMock.mockResolvedValueOnce(new Response('{}'));
    await client.fetchWithAuth(API, '/user/me');

    expect(sentAuthorization(2)).toBe(`Bearer ${renewed}`);
  });

  it('fail every request waiting on that refresh, with one refresh sent', async () => {
    client.setAccessToken(token('user-a', -60));
    fetchMock.mockResolvedValueOnce(answer(503));

    const results = await Promise.allSettled([
      client.fetchWithAuth(API, '/user/me'),
      client.fetchWithAuth(API, '/user/usage'),
    ]);

    expect(results.map((result) => result.status)).toEqual(['rejected', 'rejected']);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});

describe('refresh refused with 401 or 403', () => {
  it.each([401, 403])('ends the session, and says it expired: %s', async (status) => {
    client.setAccessToken(token('user-a', -60));
    fetchMock.mockResolvedValueOnce(new Response('{}', { status }));

    await expect(client.fetchWithAuth(API, '/user/me')).rejects.toMatchObject({
      code: 'TOKEN_EXPIRED',
    });

    expect(client.getAccessToken()).toBeNull();
    expect(authExpiredEvents).toBe(1);
    expect(accountChangedEvents).toBe(0);
  });

  it('says the account changed when another session took its place meanwhile', async () => {
    client.setAccessToken(token('user-a', 900));
    fetchMock.mockImplementationOnce(async () => {
      // Signed in as someone else in this tab while the request was out.
      client.setAccessToken(token('user-b', 900));
      return new Response('{}', { status: 401 });
    });

    await expect(client.fetchWithAuth(API, '/user/me')).rejects.toMatchObject({
      code: 'ACCOUNT_CHANGED',
    });
  });
});

// A sign-in that ends at an identity provider comes back by navigation: the
// cookie is the new account's, and no response ever handed this tab a token.
describe('taking up a session a redirect signed in', () => {
  it('installs the token of the account the cookie names', async () => {
    const issued = token('sso-user', 900);
    fetchMock.mockResolvedValueOnce(refreshAnswer(issued));

    await expect(client.resumeBrowserSession(API)).resolves.toBe('sso-user');

    expect(String(fetchMock.mock.calls[0][0])).toBe(`${API}/auth/refresh`);
    expect(fetchMock.mock.calls[0][1]).toMatchObject({ method: 'POST', credentials: 'include' });
    expect(client.getAccessToken()).toBe(issued);
    expect(sessionStorage.getItem('access_token')).toBe(issued);
  });

  // An ordinary refresh refuses this as another tab's account change. Here the
  // change is this tab's own sign-in.
  it.each([
    ['a live token', 900],
    ['an expired token', -60],
  ])('replaces %s the tab still holds for the account it showed before', async (_name, life) => {
    client.setAccessToken(token('before', life));
    const issued = token('sso-user', 900);
    fetchMock.mockResolvedValueOnce(refreshAnswer(issued));
    fetchMock.mockResolvedValueOnce(new Response('{}'));

    await expect(client.resumeBrowserSession(API)).resolves.toBe('sso-user');
    await client.fetchWithAuth(API, '/user/me');

    expect(accountChangedEvents).toBe(0);
    expect(authExpiredEvents).toBe(0);
    expect(sentAuthorization(1)).toBe(`Bearer ${issued}`);
  });

  it('lifts the block an account change in another tab left', async () => {
    client.setAccessToken(token('user-a', -60));
    fetchMock.mockResolvedValueOnce(refreshAnswer(token('user-b', 900)));
    await expect(client.fetchWithAuth(API, '/user/me')).rejects.toMatchObject({
      code: 'ACCOUNT_CHANGED',
    });

    const issued = token('sso-user', 900);
    fetchMock.mockResolvedValueOnce(refreshAnswer(issued));
    await expect(client.resumeBrowserSession(API)).resolves.toBe('sso-user');

    fetchMock.mockResolvedValueOnce(new Response('{}'));
    await client.fetchWithAuth(API, '/user/me');
    expect(sentAuthorization(2)).toBe(`Bearer ${issued}`);
  });

  it('shares its request with a refresh the page starts meanwhile', async () => {
    client.setAccessToken(token('before', -60));
    const issued = token('sso-user', 900);
    fetchMock.mockResolvedValueOnce(refreshAnswer(issued));
    fetchMock.mockResolvedValueOnce(new Response('{}'));

    // The provider's first look for a user, as the page finishes the sign-in.
    const [userId] = await Promise.all([
      client.resumeBrowserSession(API),
      client.fetchWithAuth(API, '/user/me'),
    ]);

    expect(userId).toBe('sso-user');
    expect(fetchMock.mock.calls.map(([url]) => String(url))).toEqual([
      `${API}/auth/refresh`,
      `${API}/user/me`,
    ]);
    expect(sentAuthorization(1)).toBe(`Bearer ${issued}`);
    expect(accountChangedEvents).toBe(0);
  });

  it('installs nothing from a refresh that was already under way for the earlier account', async () => {
    client.setAccessToken(token('before', -60));
    let answerEarlier: (response: Response) => void = () => undefined;
    fetchMock.mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          answerEarlier = resolve;
        }),
    );
    const earlier = client.fetchWithAuth(API, '/user/me');
    // Without Web Locks the two are not held apart; the generation is what
    // keeps the earlier answer out.
    await Promise.resolve();

    const issued = token('sso-user', 900);
    fetchMock.mockResolvedValueOnce(refreshAnswer(issued));
    const resumed = client.resumeBrowserSession(API);
    answerEarlier(refreshAnswer(token('before', 900)));

    await expect(earlier).rejects.toMatchObject({ code: 'ACCOUNT_CHANGED' });
    await expect(resumed).resolves.toBe('sso-user');
    expect(client.getAccessToken()).toBe(issued);
    expect(accountChangedEvents).toBe(0);
  });

  it.each([401, 403])(
    'resolves to nobody when the browser holds no session: %s',
    async (status) => {
      client.setAccessToken(token('before', 900));
      fetchMock.mockResolvedValueOnce(new Response('{}', { status }));

      await expect(client.resumeBrowserSession(API)).resolves.toBeNull();

      // The account the tab showed before is gone either way: the cookie is not its.
      expect(client.getAccessToken()).toBeNull();
      expect(authExpiredEvents).toBe(1);
    },
  );

  it('throws when the gateway cannot say', async () => {
    fetchMock.mockResolvedValueOnce(new Response('busy', { status: 503 }));

    await expect(client.resumeBrowserSession(API)).rejects.toMatchObject({ statusCode: 503 });

    expect(client.getAccessToken()).toBeNull();
    expect(authExpiredEvents).toBe(0);
  });

  // The page still shows the account it showed before the round trip. Left
  // without a token, its next refresh would install the cookie's account
  // under that page, with nothing to compare it against.
  it('keeps the token the tab held when the gateway cannot say', async () => {
    const before = token('before', -60);
    client.setAccessToken(before);
    fetchMock.mockResolvedValueOnce(new Response('busy', { status: 503 }));

    await expect(client.resumeBrowserSession(API)).rejects.toMatchObject({ statusCode: 503 });

    expect(client.getAccessToken()).toBe(before);
    expect(sessionStorage.getItem('access_token')).toBe(before);

    fetchMock.mockResolvedValueOnce(refreshAnswer(token('sso-user', 900)));
    await expect(client.fetchWithAuth(API, '/user/me')).rejects.toMatchObject({
      code: 'ACCOUNT_CHANGED',
    });
    expect(accountChangedEvents).toBe(1);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it('starts in a new document when this one is kept signed out', async () => {
    const reload = vi.fn();
    vi.stubGlobal('location', { ...window.location, reload });
    client.keepDocumentSignedOut();

    await expect(client.resumeBrowserSession(API)).resolves.toBeNull();

    expect(fetchMock).not.toHaveBeenCalled();
    expect(reload).toHaveBeenCalledTimes(1);
  });
});
