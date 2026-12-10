/**
 * Whether pgAdmin asks for a login of its own is a per-host setting, so this
 * route has to hold as if it were the only thing between the public internet
 * and a database console. These tests pin the deny paths first, and every one
 * of them also proves the proxy was never called: a gate that answers 403
 * while still forwarding the request is no gate at all.
 */
import { NextRequest } from 'next/server';
import { describe, expect, it, vi } from 'vitest';

import {
  FRAMEABLE_POLICY,
  FRAMING,
  ORIGIN_WIDE_HEADERS,
  WORKER_SCRIPT,
  widestWorkerScope,
} from '@/test-utils/proxiedApps';

import { GET, POST } from './route';

const VERIFY_URL = '/internal/verify-admin';

type Upstream = (url: string, init: RequestInit) => Response | Promise<Response>;

/**
 * Route both outbound calls the handler can make. `verify` stands in for
 * FastAPI, `upstream` for pgAdmin; either may be omitted by a test that
 * expects it never to be reached.
 */
function stubFetch(handlers: { verify?: Upstream; upstream?: Upstream }) {
  const verify = vi.fn(handlers.verify ?? (() => new Response(null, { status: 500 })));
  const upstream = vi.fn(handlers.upstream ?? (() => new Response('pgadmin', { status: 200 })));

  vi.stubGlobal(
    'fetch',
    vi.fn((input: RequestInfo | URL, init: RequestInit = {}) => {
      const url = String(input);
      return url.includes(VERIFY_URL) ? verify(url, init) : upstream(url, init);
    }),
  );

  return { verify, upstream };
}

function request(
  path = '/pgadmin/browser/',
  init: { method?: string; cookie?: string; headers?: Record<string, string> } = {},
) {
  const headers = new Headers({ host: 'freeinference.org', ...init.headers });
  if (init.cookie) headers.set('cookie', init.cookie);
  return new NextRequest(`https://freeinference.org${path}`, {
    method: init.method ?? 'GET',
    headers,
    ...(init.method === 'POST' ? { body: 'payload' } : {}),
  });
}

describe('pgAdmin proxy — denial', () => {
  it('sends a request with no session to the login page, without asking the backend', async () => {
    const { verify, upstream } = stubFetch({});

    const response = await GET(request());

    expect(response.status).toBe(302);
    // Relative on purpose: an absolute URL is built from the Host this app
    // sees, which behind the tunnel is its own bind address.
    expect(response.headers.get('location')).toBe('/login');
    expect(verify).not.toHaveBeenCalled();
    expect(upstream).not.toHaveBeenCalled();
  });

  it('sends an expired session to the login page', async () => {
    const { upstream } = stubFetch({ verify: () => new Response(null, { status: 401 }) });

    const response = await GET(request('/pgadmin/', { cookie: 'refresh_token=stale' }));

    expect(response.status).toBe(302);
    expect(upstream).not.toHaveBeenCalled();
  });

  it('refuses a signed-in non-admin', async () => {
    const { upstream } = stubFetch({ verify: () => new Response(null, { status: 403 }) });

    const response = await GET(request('/pgadmin/', { cookie: 'refresh_token=user' }));

    expect(response.status).toBe(403);
    expect(upstream).not.toHaveBeenCalled();
  });

  it('refuses when the backend cannot be reached, rather than falling through', async () => {
    const { upstream } = stubFetch({
      verify: () => {
        throw new Error('ECONNREFUSED');
      },
    });

    const response = await GET(request('/pgadmin/', { cookie: 'refresh_token=admin' }));

    expect(response.status).toBe(403);
    expect(upstream).not.toHaveBeenCalled();
  });

  it('refuses on any unexpected verdict from the backend', async () => {
    const { upstream } = stubFetch({ verify: () => new Response(null, { status: 500 }) });

    const response = await GET(request('/pgadmin/', { cookie: 'refresh_token=admin' }));

    expect(response.status).toBe(403);
    expect(upstream).not.toHaveBeenCalled();
  });
});

describe('pgAdmin proxy — the admin check', () => {
  it("asks with the browser's cookie and User-Agent", async () => {
    const { verify } = stubFetch({ verify: () => new Response(null, { status: 200 }) });
    const userAgent = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 14_5) Chrome/131.0';

    await GET(
      request('/pgadmin/', {
        cookie: 'refresh_token=admin',
        headers: { 'user-agent': userAgent },
      }),
    );

    expect(verify).toHaveBeenCalledOnce();
    const headers = new Headers(verify.mock.calls[0][1].headers);
    expect(headers.get('cookie')).toBe('refresh_token=admin');
    expect(headers.get('user-agent')).toBe(userAgent);
  });

  it('sends no User-Agent of its own when the browser sent none', async () => {
    const { verify } = stubFetch({ verify: () => new Response(null, { status: 200 }) });

    await GET(request('/pgadmin/', { cookie: 'refresh_token=admin' }));

    const headers = new Headers(verify.mock.calls[0][1].headers);
    expect(headers.has('user-agent')).toBe(false);
  });
});

describe('pgAdmin proxy — forwarding', () => {
  const admin = { cookie: 'refresh_token=admin; pga4_session=abc' };

  it('passes an admin through, preserving path and query', async () => {
    const { upstream } = stubFetch({
      verify: () => new Response(null, { status: 200 }),
      upstream: () => new Response('<html>pgadmin</html>', { status: 200 }),
    });

    const response = await GET(request('/pgadmin/browser/js/utils.js?ver=8', admin));

    expect(response.status).toBe(200);
    await expect(response.text()).resolves.toBe('<html>pgadmin</html>');
    expect(upstream).toHaveBeenCalledOnce();
    // URL drops the default port, so the :80 in the env default disappears here.
    expect(upstream.mock.calls[0][0]).toBe('http://pgadmin/pgadmin/browser/js/utils.js?ver=8');
  });

  it('keeps pgAdmin’s own cookie but not the console session', async () => {
    const { upstream } = stubFetch({ verify: () => new Response(null, { status: 200 }) });

    await GET(request('/pgadmin/', admin));

    const sent = new Headers(upstream.mock.calls[0][1].headers as HeadersInit).get('cookie');
    expect(sent).toBe('pga4_session=abc');
  });

  it('strips both default and deployment-scoped console sessions', async () => {
    vi.stubEnv('REFRESH_TOKEN_COOKIE_NAME', 'hybridinference_example_refresh');
    const { upstream } = stubFetch({ verify: () => new Response(null, { status: 200 }) });

    await GET(
      request('/pgadmin/', {
        cookie:
          'refresh_token=another-stack; hybridinference_example_refresh=admin; pga4_session=abc',
      }),
    );

    const sent = new Headers(upstream.mock.calls[0][1].headers as HeadersInit).get('cookie');
    expect(sent).toBe('pga4_session=abc');
    vi.unstubAllEnvs();
  });

  it('forwards the method for a non-GET request', async () => {
    const { upstream } = stubFetch({ verify: () => new Response(null, { status: 200 }) });

    await POST(request('/pgadmin/login', { ...admin, method: 'POST' }));

    expect(upstream.mock.calls[0][1].method).toBe('POST');
  });

  it('drops content-encoding, which fetch has already applied', async () => {
    stubFetch({
      verify: () => new Response(null, { status: 200 }),
      upstream: () =>
        new Response('plain bytes', {
          status: 200,
          headers: { 'content-encoding': 'gzip', 'content-type': 'text/html' },
        }),
    });

    const response = await GET(request('/pgadmin/', admin));

    expect(response.headers.get('content-encoding')).toBeNull();
    expect(response.headers.get('content-type')).toBe('text/html');
  });

  it('keeps pgAdmin’s cookies under /pgadmin and never relays the console’s', async () => {
    // pgAdmin shares the console's origin: a cookie it sets on `/` reaches the
    // console and the API, and one named like the console's replaces it.
    const upstreamHeaders = new Headers({ 'content-type': 'text/html' });
    upstreamHeaders.append('set-cookie', 'pga4_session=abc; Path=/; HttpOnly');
    upstreamHeaders.append('set-cookie', 'refresh_token=planted; Path=/; HttpOnly');
    upstreamHeaders.append('set-cookie', 'hi_locale=xx; Domain=freeinference.org; Path=/');
    upstreamHeaders.append('set-cookie', 'PGADMIN_LANGUAGE=en; Domain=freeinference.org');
    stubFetch({
      verify: () => new Response(null, { status: 200 }),
      upstream: () => new Response('ok', { status: 200, headers: upstreamHeaders }),
    });

    const response = await GET(request('/pgadmin/', admin));

    expect(response.headers.getSetCookie()).toEqual([
      'pga4_session=abc; Path=/pgadmin; HttpOnly',
      'PGADMIN_LANGUAGE=en; Path=/pgadmin',
    ]);
  });

  // pgAdmin is served on the console's origin, so a file it serves back with no
  // type, sniffed into a page, would run as the console. It sets its own
  // headers; the proxy always turns sniffing off, and fills in framing where
  // pgAdmin leaves it out.
  it('adds nosniff and same-origin framing when pgAdmin sets neither', async () => {
    stubFetch({
      verify: () => new Response(null, { status: 200 }),
      upstream: () => new Response(new TextEncoder().encode('<script>steal()</script>')),
    });

    const response = await GET(request('/pgadmin/browser/', admin));

    expect(response.headers.get('content-type')).toBeNull();
    expect(response.headers.get('x-content-type-options')).toBe('nosniff');
    expect(response.headers.get('x-frame-options')).toBe('SAMEORIGIN');
  });

  it('keeps pgAdmin’s own X-Frame-Options', async () => {
    stubFetch({
      verify: () => new Response(null, { status: 200 }),
      upstream: () =>
        new Response('<html>pgadmin</html>', {
          headers: {
            'content-type': 'text/html; charset=utf-8',
            'x-content-type-options': 'nosniff',
            'x-frame-options': 'DENY',
          },
        }),
    });

    const response = await GET(request('/pgadmin/browser/', admin));

    expect(response.headers.get('x-content-type-options')).toBe('nosniff');
    expect(response.headers.get('x-frame-options')).toBe('DENY');
  });

  // A browser lets any site frame a response whose X-Frame-Options is neither
  // DENY nor SAMEORIGIN, so pgAdmin's own is relayed only when it is one of
  // those two -- its default SAMEORIGIN, which frames its own panels, among
  // them -- and SAMEORIGIN is sent otherwise, with a frame-ancestors policy to
  // match.
  it.each(FRAMING)(
    'relays pgAdmin’s X-Frame-Options "%s" as "%s"',
    async (sent, relayed, policy) => {
      stubFetch({
        verify: () => new Response(null, { status: 200 }),
        upstream: () =>
          new Response('<html>pgadmin</html>', {
            headers: { 'content-type': 'text/html; charset=utf-8', 'x-frame-options': sent },
          }),
      });

      const response = await GET(request('/pgadmin/browser/', admin));

      expect(response.headers.get('x-frame-options')).toBe(relayed);
      expect(response.headers.get('content-security-policy')).toBe(policy);
    },
  );

  // A browser obeys a frame-ancestors directive in place of X-Frame-Options,
  // so pgAdmin's own policy could let any site frame it. It enforces every
  // policy a response sends: the console's follows pgAdmin's, which is relayed
  // as sent.
  it.each([
    ['SAMEORIGIN', "frame-ancestors 'self'"],
    ['DENY', "frame-ancestors 'none'"],
  ])('adds a frame-ancestors policy after pgAdmin’s own, with %s', async (framing, policy) => {
    stubFetch({
      verify: () => new Response(null, { status: 200 }),
      upstream: () =>
        new Response('<html>pgadmin</html>', {
          headers: {
            'content-type': 'text/html; charset=utf-8',
            'content-security-policy': FRAMEABLE_POLICY,
            'x-frame-options': framing,
          },
        }),
    });

    const response = await GET(request('/pgadmin/browser/', admin));

    expect(response.headers.get('content-security-policy')).toBe(`${FRAMEABLE_POLICY}, ${policy}`);
  });

  // `nosniff` is the header's only meaningful value. Any other pgAdmin sends
  // leaves sniffing on -- of several, a browser reads the first -- so it is
  // replaced, whatever it says.
  it.each(['none', '', 'none, nosniff'])(
    'sends nosniff in place of pgAdmin’s own X-Content-Type-Options "%s"',
    async (value) => {
      stubFetch({
        verify: () => new Response(null, { status: 200 }),
        upstream: () =>
          new Response(new TextEncoder().encode('<script>steal()</script>'), {
            headers: { 'x-content-type-options': value, 'x-frame-options': 'DENY' },
          }),
      });

      const response = await GET(request('/pgadmin/browser/', admin));

      expect(response.headers.get('x-content-type-options')).toBe('nosniff');
      expect(response.headers.get('x-frame-options')).toBe('DENY');
    },
  );

  // pgAdmin setting nosniff itself still gets same-origin framing.
  it('adds same-origin framing to a response that sets only nosniff', async () => {
    stubFetch({
      verify: () => new Response(null, { status: 200 }),
      upstream: () =>
        new Response('<html>pgadmin</html>', {
          headers: {
            'content-type': 'text/html; charset=utf-8',
            'x-content-type-options': 'nosniff',
          },
        }),
    });

    const response = await GET(request('/pgadmin/browser/', admin));

    expect(response.headers.get('x-content-type-options')).toBe('nosniff');
    expect(response.headers.get('x-frame-options')).toBe('SAMEORIGIN');
  });

  // A browser lets a service worker claim the directory of its script, or what
  // Service-Worker-Allowed names instead. The directory of a script at the bare
  // /pgadmin is `/`: a worker served there, header or no header, would answer
  // for every page of the console. Whatever pgAdmin sends, a worker it serves
  // stays under /pgadmin, and no wider than its own directory.
  it.each([
    // The path, pgAdmin's own Service-Worker-Allowed ('' for none), and the
    // widest scope a worker served there may claim.
    ['/pgadmin', '', '/pgadmin/'],
    ['/pgadmin', '/', '/pgadmin/'],
    ['/pgadmin/sw.js', '/', '/pgadmin/'],
    ['/pgadmin/browser/js/sw.js', '/pgadmin/', '/pgadmin/browser/js/'],
  ])(
    'keeps a service worker served at %s, with Service-Worker-Allowed "%s", to %s',
    async (path, allowed, scope) => {
      stubFetch({
        verify: () => new Response(null, { status: 200 }),
        upstream: () =>
          new Response(WORKER_SCRIPT, {
            headers: {
              'content-type': 'text/javascript',
              ...(allowed ? { 'service-worker-allowed': allowed } : {}),
            },
          }),
      });

      const response = await GET(request(path, admin));

      expect(widestWorkerScope(path, response)).toBe(scope);
      expect(response.headers.get('service-worker-allowed')).toBe(scope);
      expect(response.headers.get('content-type')).toBe('text/javascript');
    },
  );

  it('relays no header that acts on the whole origin', async () => {
    const csp = "default-src 'self'";
    stubFetch({
      verify: () => new Response(null, { status: 200 }),
      upstream: () =>
        new Response('<html>pgadmin</html>', {
          headers: { ...ORIGIN_WIDE_HEADERS, 'content-security-policy': csp },
        }),
    });

    const response = await GET(request('/pgadmin/browser/', admin));

    for (const name of Object.keys(ORIGIN_WIDE_HEADERS)) {
      expect(response.headers.has(name), name).toBe(false);
    }
    // One that acts on this response alone is pgAdmin's to set; the console's
    // frame-ancestors policy follows it.
    expect(response.headers.get('content-security-policy')).toBe(`${csp}, frame-ancestors 'self'`);
  });

  it('folds a redirect aimed at the container back to a path', async () => {
    // The container name resolves nowhere in a browser, so an absolute
    // redirect built from the Host pgAdmin saw would strand the client.
    stubFetch({
      verify: () => new Response(null, { status: 200 }),
      upstream: () =>
        new Response(null, {
          status: 302,
          headers: { location: 'http://pgadmin/pgadmin/browser/?x=1' },
        }),
    });

    const response = await GET(request('/pgadmin/', admin));

    expect(response.headers.get('location')).toBe('/pgadmin/browser/?x=1');
  });

  it('folds a redirect that names the container on some other port', async () => {
    // What production actually served: pgAdmin's ProxyFix had taken the port
    // out of x-forwarded-port, so the container it named was `pgadmin:3001`,
    // and matching the upstream by origin let it straight through.
    stubFetch({
      verify: () => new Response(null, { status: 200 }),
      upstream: () =>
        new Response(null, {
          status: 308,
          headers: { location: 'http://pgadmin:3001/pgadmin/' },
        }),
    });

    const response = await GET(request('/pgadmin', admin));

    expect(response.headers.get('location')).toBe('/pgadmin/');
  });

  it('withholds the port Next fills in for itself, which pgAdmin would trust', async () => {
    // Left in place, pgAdmin answers a slash-less path with a 308 to
    // `http://pgadmin:3001/…` — the console's own port on a name only Docker
    // can resolve.
    const { upstream } = stubFetch({ verify: () => new Response(null, { status: 200 }) });

    await GET(request('/pgadmin', { ...admin, headers: { 'x-forwarded-port': '3001' } }));

    const sent = new Headers(upstream.mock.calls[0][1].headers as HeadersInit);
    expect(sent.get('x-forwarded-port')).toBeNull();
    expect(sent.get('x-forwarded-host')).toBe('freeinference.org');
  });

  it('leaves a redirect that already is a path alone', async () => {
    stubFetch({
      verify: () => new Response(null, { status: 200 }),
      upstream: () => new Response(null, { status: 302, headers: { location: '/pgadmin/login' } }),
    });

    const response = await GET(request('/pgadmin/', admin));

    expect(response.headers.get('location')).toBe('/pgadmin/login');
  });

  // Resolving dot segments can leave a path that starts with two slashes,
  // which a browser reads as another site: `/pgadmin/..//evil.example/` stays
  // on this one as pgAdmin sent it, but folded to `//evil.example/` it would
  // leave. A relative Location that would not fold to a path under /pgadmin is
  // relayed as is.
  it.each([
    '/pgadmin/..//evil.example/',
    '/..//evil.example',
    '/.//evil.example',
    '/pgadmin/%2e%2e//evil.example/',
    '/pgadmin/../\\evil.example/',
  ])('never folds %s into an address on another site', async (location) => {
    stubFetch({
      verify: () => new Response(null, { status: 200 }),
      upstream: () => new Response(null, { status: 302, headers: { location } }),
    });

    const response = await GET(request('/pgadmin/login', admin));

    const relayed = response.headers.get('location') ?? '';
    expect(relayed).toBe(location);
    expect(new URL(relayed, 'https://freeinference.org/pgadmin/login').origin).toBe(
      'https://freeinference.org',
    );
  });

  // One that names the container outside /pgadmin is not relayed either: the
  // browser would be shown the container's name, which resolves nowhere, or
  // through a DNS search domain on some other host of the visitor's network.
  // It becomes a path on the console's origin, where pgAdmin could send the
  // visitor anyway, its leading slashes made one.
  it.each([
    ['http://pgadmin//evil.example/x', '/evil.example/x'],
    ['http://pgadmin/\\evil.example', '/evil.example'],
    ['http://pgadmin:3001/pgadmin/..//evil.example/', '/evil.example/'],
    ['//pgadmin//evil.example/x?y=1', '/evil.example/x?y=1'],
    ['/\\pgadmin/elsewhere', '/elsewhere'],
    ['http://pgadmin/elsewhere#top', '/elsewhere#top'],
  ])('turns %s, which names the container, into %s on the console', async (location, expected) => {
    stubFetch({
      verify: () => new Response(null, { status: 200 }),
      upstream: () => new Response(null, { status: 302, headers: { location } }),
    });

    const response = await GET(request('/pgadmin/login', admin));

    const folded = response.headers.get('location') ?? '';
    expect(folded).toBe(expected);
    expect(new URL(folded, 'https://freeinference.org/pgadmin/login').origin).toBe(
      'https://freeinference.org',
    );
  });

  it('folds a redirect through dot segments to the path under /pgadmin it names', async () => {
    stubFetch({
      verify: () => new Response(null, { status: 200 }),
      upstream: () =>
        new Response(null, {
          status: 302,
          headers: { location: 'http://pgadmin/pgadmin/browser/../login?x=1' },
        }),
    });

    const response = await GET(request('/pgadmin/', admin));

    expect(response.headers.get('location')).toBe('/pgadmin/login?x=1');
  });

  it('leaves a redirect elsewhere on the console alone', async () => {
    stubFetch({
      verify: () => new Response(null, { status: 200 }),
      upstream: () => new Response(null, { status: 302, headers: { location: '/login?next=1' } }),
    });

    const response = await GET(request('/pgadmin/', admin));

    expect(response.headers.get('location')).toBe('/login?next=1');
  });

  it('reports a stopped pgAdmin as a bad gateway', async () => {
    stubFetch({
      verify: () => new Response(null, { status: 200 }),
      upstream: () => {
        throw new Error('ECONNREFUSED');
      },
    });

    const response = await GET(request('/pgadmin/', admin));

    expect(response.status).toBe(502);
  });
});
