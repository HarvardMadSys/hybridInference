import { NextRequest } from 'next/server';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import {
  FRAMEABLE_POLICY,
  FRAMING,
  ORIGIN_WIDE_HEADERS,
  WORKER_SCRIPT,
  widestWorkerScope,
} from '@/test-utils/proxiedApps';

import { GET, HEAD, PATCH, POST } from './route';

const WEB = 'http://agent-web:3000';
const API = 'http://agent-control-plane:8000';

type Upstream = (url: string, init: RequestInit) => Response | Promise<Response>;

function stubFetch(handler: Upstream = () => new Response('upstream')) {
  const upstream = vi.fn(handler);
  vi.stubGlobal('fetch', upstream);
  return upstream;
}

function request(
  path = '/agents',
  init: { method?: string; body?: string; headers?: Record<string, string> } = {},
) {
  return new NextRequest(`https://freeinference.org${path}`, {
    method: init.method || 'GET',
    headers: { host: 'freeinference.org', ...init.headers },
    ...(init.body === undefined ? {} : { body: init.body }),
  });
}

describe('/agents runtime proxy', () => {
  beforeEach(() => {
    vi.stubEnv('AGENT_WEB_INTERNAL_URL', WEB);
    vi.stubEnv('AGENT_CONTROL_PLANE_INTERNAL_URL', API);
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllEnvs();
    vi.unstubAllGlobals();
  });

  it('keeps the /agents prefix for the web app and preserves the query', async () => {
    const upstream = stubFetch();

    await GET(request('/agents/jobs/job-1?tab=output'));

    expect(String(upstream.mock.calls[0][0])).toBe(
      'http://agent-web:3000/agents/jobs/job-1?tab=output',
    );
  });

  it('strips /agents/api before forwarding to the control plane', async () => {
    const upstream = stubFetch();

    await GET(request('/agents/api/v1/jobs/job-1/events?after=3'));

    expect(String(upstream.mock.calls[0][0])).toBe(
      'http://agent-control-plane:8000/v1/jobs/job-1/events?after=3',
    );
  });

  it.each([
    '/agents/api/v1/agent/worker/claim',
    '/agents/api/v1/agent/worker/jobs/job-1/heartbeat',
    '/agents/api/v1/agent/host/register',
    '/agents/api/v1/agent/hosts/profiling-policy',
    // The control plane decodes escapes before it routes.
    '/agents/api/v1/agent/%77orker/claim',
    '/agents/api/v1/agent/worker%2Fclaim',
    '/agents/api/v1/agent/%68ost%73/profiling-policy',
    // A malformed escape elsewhere does not stop the rest being decoded.
    '/agents/api/v1/agent/%77orker/claim%E0%A4%A',
    // Doubled slashes and dot segments, as the control plane might see them.
    '/agents/api//v1/agent/worker/wait',
    '/agents/api/v1/agent/x%2F..%2Fworker/claim',
    // A decoded `?`, `#` or `\` must not end or re-anchor the path being checked.
    '/agents/api/v1/agent/x%3F/%2e%2e/worker/claim',
    '/agents/api/v1/agent/x%23/%2e%2e/worker/claim',
    '/agents/api/v1/agent/x%3F%2F..%2Fworker/claim',
    '/agents/api/%5Cv1/agent/worker/claim',
    '/agents/api/v1%5Cagent%5Cworker%5Cclaim',
  ])('refuses %s, which only a Cloud Agent server calls', async (path) => {
    const upstream = stubFetch();

    const response = await POST(request(path, { method: 'POST', body: '{}' }));

    expect(response.status).toBe(404);
    await expect(response.text()).resolves.toBe('Not found.');
    expect(upstream).not.toHaveBeenCalled();
  });

  it.each([
    ['/agents/api/v1/agent/threads', 'http://agent-control-plane:8000/v1/agent/threads'],
    [
      '/agents/api/v1/agent/environment-runs/run-1',
      'http://agent-control-plane:8000/v1/agent/environment-runs/run-1',
    ],
    ['/agents/api/v1/agent/workers', 'http://agent-control-plane:8000/v1/agent/workers'],
    [
      '/agents/api/v1/compute/node-registrations/node-1',
      'http://agent-control-plane:8000/v1/compute/node-registrations/node-1',
    ],
    ['/agents/worker/claim', 'http://agent-web:3000/agents/worker/claim'],
  ])('still forwards %s', async (path, expected) => {
    const upstream = stubFetch();

    await GET(request(path));

    expect(String(upstream.mock.calls[0][0])).toBe(expected);
  });

  it('maps the bare API prefix to the control-plane root', async () => {
    const upstream = stubFetch();

    await GET(request('/agents/api'));

    expect(String(upstream.mock.calls[0][0])).toBe('http://agent-control-plane:8000/');
  });

  it.each([
    ['AGENT_WEB_INTERNAL_URL', 'AGENT_CONTROL_PLANE_INTERNAL_URL'],
    ['AGENT_CONTROL_PLANE_INTERNAL_URL', 'AGENT_WEB_INTERNAL_URL'],
  ])('answers 404 when %s is the only configured target', async (present, absent) => {
    vi.stubEnv(present, present === 'AGENT_WEB_INTERNAL_URL' ? WEB : API);
    vi.stubEnv(absent, '');
    const upstream = stubFetch();

    const response = await GET(request('/agents'));

    expect(response.status).toBe(404);
    await expect(response.text()).resolves.toBe('Not found.');
    expect(upstream).not.toHaveBeenCalled();
  });

  it('answers 404 when neither target is configured', async () => {
    vi.stubEnv('AGENT_WEB_INTERNAL_URL', '');
    vi.stubEnv('AGENT_CONTROL_PLANE_INTERNAL_URL', '');
    const upstream = stubFetch();

    const response = await GET(request('/agents'));

    expect(response.status).toBe(404);
    expect(upstream).not.toHaveBeenCalled();
  });

  it('answers 502 without exposing a malformed internal target', async () => {
    vi.stubEnv('AGENT_WEB_INTERNAL_URL', 'not a URL with an internal password');
    const upstream = stubFetch();

    const response = await GET(request('/agents'));

    expect(response.status).toBe(502);
    expect(await response.text()).toBe('Agent service is not reachable.');
    expect(upstream).not.toHaveBeenCalled();
  });

  it('answers 502 without exposing the target when the service cannot be reached', async () => {
    stubFetch(() => {
      throw new Error(`connect ECONNREFUSED ${WEB}`);
    });

    const response = await GET(request('/agents'));

    expect(response.status).toBe(502);
    const body = await response.text();
    expect(body).toBe('Agent service is not reachable.');
    expect(body).not.toContain(WEB);
  });

  it('streams the request body and preserves non-GET methods', async () => {
    const upstream = stubFetch();

    await POST(request('/agents/api/v1/jobs', { method: 'POST', body: '{"model":"x"}' }));

    const init = upstream.mock.calls[0][1];
    expect(init.method).toBe('POST');
    expect((init as RequestInit & { duplex?: string }).duplex).toBe('half');
    await expect(new Response(init.body).text()).resolves.toBe('{"model":"x"}');
  });

  it('supports another body method and HEAD without inventing a body', async () => {
    const upstream = stubFetch();

    await PATCH(request('/agents/api/v1/jobs/job-1', { method: 'PATCH', body: 'patch' }));
    await HEAD(request('/agents/health', { method: 'HEAD' }));

    expect(upstream.mock.calls[0][1].method).toBe('PATCH');
    expect(upstream.mock.calls[1][1]).toMatchObject({ method: 'HEAD', body: undefined });
  });

  it('sets public forwarding headers and drops connection-scoped request headers', async () => {
    const upstream = stubFetch();

    await GET(
      request('/agents', {
        headers: {
          connection: 'keep-alive, x-private-hop',
          forwarded: 'host=attacker.invalid;proto=http',
          'x-forwarded-host': 'attacker.invalid',
          'x-forwarded-port': '1234',
          'x-forwarded-proto': 'http',
          'x-private-hop': 'remove-me',
          'x-request-id': 'keep-me',
        },
      }),
    );

    const headers = new Headers(upstream.mock.calls[0][1].headers);
    expect(headers.get('host')).toBeNull();
    expect(headers.get('connection')).toBeNull();
    expect(headers.get('x-private-hop')).toBeNull();
    expect(headers.get('forwarded')).toBeNull();
    expect(headers.get('x-request-id')).toBe('keep-me');
    expect(headers.get('x-forwarded-host')).toBe('freeinference.org');
    expect(headers.get('x-forwarded-port')).toBe('443');
    expect(headers.get('x-forwarded-proto')).toBe('https');
  });

  it('keeps the Agent session cookie but not the console session', async () => {
    const upstream = stubFetch();

    await GET(
      request('/agents/api/v1/session/me', {
        headers: { cookie: 'refresh_token=console; __Host-cloud_agent_session=agent; theme=dark' },
      }),
    );

    const sent = new Headers(upstream.mock.calls[0][1].headers).get('cookie');
    expect(sent).toBe('__Host-cloud_agent_session=agent; theme=dark');
  });

  it('strips a deployment-scoped console session cookie', async () => {
    vi.stubEnv('REFRESH_TOKEN_COOKIE_NAME', 'hybridinference_example_refresh');
    const upstream = stubFetch();

    await GET(
      request('/agents', {
        headers: { cookie: 'hybridinference_example_refresh=console; refresh_token=legacy' },
      }),
    );

    const headers = new Headers(upstream.mock.calls[0][1].headers);
    expect(headers.get('cookie')).toBeNull();
  });

  it('preserves separate Set-Cookie fields and drops encoded and hop-by-hop response headers', async () => {
    const headers = new Headers({
      connection: 'x-private-hop',
      'content-encoding': 'gzip',
      'content-length': '999',
      'content-type': 'application/json',
      'x-private-hop': 'remove-me',
    });
    headers.append('set-cookie', 'agent_session=one; Path=/agents; HttpOnly');
    headers.append('set-cookie', 'agent_csrf=two; Path=/agents');
    stubFetch(() => new Response('{}', { headers }));

    const response = await GET(request('/agents/api/v1/session'));

    expect(response.headers.getSetCookie()).toEqual([
      'agent_session=one; Path=/agents; HttpOnly',
      'agent_csrf=two; Path=/agents',
    ]);
    expect(response.headers.get('content-encoding')).toBeNull();
    expect(response.headers.get('content-length')).toBeNull();
    expect(response.headers.get('connection')).toBeNull();
    expect(response.headers.get('x-private-hop')).toBeNull();
    expect(response.headers.get('content-type')).toBe('application/json');
  });

  it('confines both services’ cookies to /agents and never relays the console’s', async () => {
    vi.stubEnv('REFRESH_TOKEN_COOKIE_NAME', 'hybridinference_example_refresh');
    const headers = new Headers();
    headers.append('set-cookie', 'agent_csrf=two; Path=/');
    headers.append('set-cookie', 'agent_pref=dark; Path=/v1/session; Domain=freeinference.org');
    headers.append('set-cookie', 'hybridinference_example_refresh=planted; Path=/; HttpOnly');
    headers.append('set-cookie', 'hybridinference_example_refresh_device=x; Path=/auth');
    headers.append('set-cookie', '__Host-cloud_agent_session=agent; Path=/; Secure; HttpOnly');
    stubFetch(() => new Response('{}', { headers }));

    const response = await GET(request('/agents/api/v1/session'));

    expect(response.headers.getSetCookie()).toEqual([
      'agent_csrf=two; Path=/agents',
      'agent_pref=dark; Path=/agents',
      // A browser accepts a __Host- cookie only on `/`, so its path stays.
      '__Host-cloud_agent_session=agent; Path=/; Secure; HttpOnly',
    ]);
  });

  // The agent is served on the console's origin, so a file it serves back with
  // no type, sniffed into a page, would run as the console. It sets its own
  // headers; the proxy always turns sniffing off, and fills in framing where
  // the agent leaves it out.
  it.each(['/agents/jobs/job-1/output', '/agents/api/v1/files/upload-1'])(
    'adds nosniff and same-origin framing to %s when the agent sets neither',
    async (path) => {
      stubFetch(() => new Response(new TextEncoder().encode('<script>steal()</script>')));

      const response = await GET(request(path));

      expect(response.headers.get('content-type')).toBeNull();
      expect(response.headers.get('x-content-type-options')).toBe('nosniff');
      expect(response.headers.get('x-frame-options')).toBe('SAMEORIGIN');
    },
  );

  it('keeps the agent’s own X-Frame-Options', async () => {
    stubFetch(
      () =>
        new Response('<html></html>', {
          headers: {
            'content-type': 'text/html; charset=utf-8',
            'x-content-type-options': 'nosniff',
            'x-frame-options': 'DENY',
          },
        }),
    );

    const response = await GET(request('/agents'));

    expect(response.headers.get('x-content-type-options')).toBe('nosniff');
    expect(response.headers.get('x-frame-options')).toBe('DENY');
  });

  // A browser lets any site frame a response whose X-Frame-Options is neither
  // DENY nor SAMEORIGIN, so the agent's own is relayed only when it is one of
  // those two, and SAMEORIGIN is sent otherwise, with a frame-ancestors policy
  // to match.
  it.each(FRAMING)(
    'relays the agent’s X-Frame-Options "%s" as "%s"',
    async (sent, relayed, policy) => {
      stubFetch(
        () =>
          new Response('<html></html>', {
            headers: { 'content-type': 'text/html; charset=utf-8', 'x-frame-options': sent },
          }),
      );

      const response = await GET(request('/agents'));

      expect(response.headers.get('x-frame-options')).toBe(relayed);
      expect(response.headers.get('content-security-policy')).toBe(policy);
    },
  );

  // A browser obeys a frame-ancestors directive in place of X-Frame-Options,
  // so the agent's own policy could let any site frame it. It enforces every
  // policy a response sends: the console's follows the agent's, which is
  // relayed as sent.
  it.each([
    ['SAMEORIGIN', "frame-ancestors 'self'"],
    ['DENY', "frame-ancestors 'none'"],
  ])('adds a frame-ancestors policy after the agent’s own, with %s', async (framing, policy) => {
    stubFetch(
      () =>
        new Response('<html></html>', {
          headers: {
            'content-type': 'text/html; charset=utf-8',
            'content-security-policy': FRAMEABLE_POLICY,
            'x-frame-options': framing,
          },
        }),
    );

    const response = await GET(request('/agents'));

    expect(response.headers.get('content-security-policy')).toBe(`${FRAMEABLE_POLICY}, ${policy}`);
  });

  // `nosniff` is the header's only meaningful value. Any other the agent sends
  // leaves sniffing on -- of several, a browser reads the first -- so it is
  // replaced, whatever it says.
  it.each(['none', '', 'none, nosniff'])(
    'sends nosniff in place of the agent’s own X-Content-Type-Options "%s"',
    async (value) => {
      stubFetch(
        () =>
          new Response(new TextEncoder().encode('<script>steal()</script>'), {
            headers: { 'x-content-type-options': value, 'x-frame-options': 'DENY' },
          }),
      );

      const response = await GET(request('/agents/api/v1/files/upload-1'));

      expect(response.headers.get('x-content-type-options')).toBe('nosniff');
      expect(response.headers.get('x-frame-options')).toBe('DENY');
    },
  );

  // An agent that sets its own framing still gets nosniff.
  it('adds nosniff to a response that sets only its own framing', async () => {
    stubFetch(
      () =>
        new Response('<html></html>', {
          headers: { 'content-type': 'text/html; charset=utf-8', 'x-frame-options': 'DENY' },
        }),
    );

    const response = await GET(request('/agents'));

    expect(response.headers.get('x-content-type-options')).toBe('nosniff');
    expect(response.headers.get('x-frame-options')).toBe('DENY');
  });

  // A browser lets a service worker claim the directory of its script, or what
  // Service-Worker-Allowed names instead. The directory of a script at the bare
  // /agents is `/`: a worker served there, header or no header, would answer
  // for every page of the console. Whatever the agent sends, a worker it serves
  // stays under the prefix of the service that served it, and no wider than
  // its own directory.
  it.each([
    // The path, the agent's own Service-Worker-Allowed ('' for none), and the
    // widest scope a worker served there may claim.
    ['/agents', '', '/agents/'],
    ['/agents', '/', '/agents/'],
    ['/agents/', '/', '/agents/'],
    ['/agents/sw.js', '/', '/agents/'],
    ['/agents/jobs/job-1/sw.js', '/agents/', '/agents/jobs/job-1/'],
    ['/agents/api', '', '/agents/api/'],
    ['/agents/api/v1/files/sw.js', '/', '/agents/api/v1/files/'],
  ])(
    'keeps a service worker served at %s, with Service-Worker-Allowed "%s", to %s',
    async (path, allowed, scope) => {
      stubFetch(
        () =>
          new Response(WORKER_SCRIPT, {
            headers: {
              'content-type': 'text/javascript',
              ...(allowed ? { 'service-worker-allowed': allowed } : {}),
            },
          }),
      );

      const response = await GET(request(path));

      expect(widestWorkerScope(path, response)).toBe(scope);
      expect(response.headers.get('service-worker-allowed')).toBe(scope);
      expect(response.headers.get('content-type')).toBe('text/javascript');
    },
  );

  it.each(['/agents', '/agents/api/v1/files/upload-1'])(
    'relays no header from %s that acts on the whole origin',
    async (path) => {
      const csp = "default-src 'self'";
      stubFetch(
        () =>
          new Response('{}', {
            headers: { ...ORIGIN_WIDE_HEADERS, 'content-security-policy': csp },
          }),
      );

      const response = await GET(request(path));

      for (const name of Object.keys(ORIGIN_WIDE_HEADERS)) {
        expect(response.headers.has(name), name).toBe(false);
      }
      // One that acts on this response alone is the agent's to set; the console's
      // frame-ancestors policy follows it.
      expect(response.headers.get('content-security-policy')).toBe(
        `${csp}, frame-ancestors 'self'`,
      );
    },
  );

  it('folds internal redirects back through the public API prefix', async () => {
    stubFetch(
      () =>
        new Response(null, {
          status: 307,
          headers: { location: 'http://agent-control-plane:9000/v1/jobs/job-2?view=1' },
        }),
    );

    const response = await GET(request('/agents/api/v1/jobs/job-1'));

    expect(response.headers.get('location')).toBe('/agents/api/v1/jobs/job-2?view=1');
    expect(response.headers.get('location')).not.toContain('agent-control-plane');
  });

  it('folds a control-plane redirect to the configured web service', async () => {
    stubFetch(
      () =>
        new Response(null, {
          status: 303,
          headers: { location: 'http://agent-web:3000/agents/jobs/job-2' },
        }),
    );

    const response = await GET(request('/agents/api/v1/jobs/job-1'));

    expect(response.headers.get('location')).toBe('/agents/jobs/job-2');
    expect(response.headers.get('location')).not.toContain('agent-web');
  });

  it('selects same-origin redirect targets by their longest matching base path', async () => {
    vi.stubEnv('AGENT_WEB_INTERNAL_URL', 'http://agent:3000/services');
    vi.stubEnv('AGENT_CONTROL_PLANE_INTERNAL_URL', 'http://agent:3000/services/api');
    stubFetch(
      () =>
        new Response(null, {
          status: 303,
          headers: { location: 'http://agent:3000/services/api/v1/jobs/job-2' },
        }),
    );

    const response = await GET(request('/agents/jobs/job-1'));

    expect(response.headers.get('location')).toBe('/agents/api/v1/jobs/job-2');
    expect(response.headers.get('location')).not.toContain('/services/api');
  });

  it.each([
    ['/agents/projects/42/', 'login?next=1', '/agents/projects/42/login?next=1'],
    ['/agents/api/v1/jobs/job-1/', '../signin', '/agents/api/v1/jobs/signin'],
  ])(
    'resolves a path-relative redirect from %s against the effective upstream URL',
    async (path, location, expected) => {
      stubFetch(() => new Response(null, { status: 307, headers: { location } }));

      const response = await GET(request(path));

      expect(response.headers.get('location')).toBe(expected);
    },
  );

  // Resolving dot segments can leave a path that starts with two slashes,
  // which a browser reads as another site: `/agents/..//evil.example/` stays
  // on this one as the agent sent it, but folded to `//evil.example/` it would
  // leave. A relative Location that would not fold to a path under its public
  // prefix is relayed as is.
  it.each([
    ['/agents/login', '/agents/..//evil.example/'],
    ['/agents/login', '/agents/%2e%2e//evil.example/'],
    ['/agents/login', '/agents/x/../..//evil.example/'],
    ['/agents/login', '..//evil.example/'],
    ['/agents/login', '/agents/../\\evil.example/'],
  ])(
    'never folds a redirect from %s to %s into an address on another site',
    async (path, location) => {
      stubFetch(() => new Response(null, { status: 303, headers: { location } }));

      const response = await GET(request(path));

      const relayed = response.headers.get('location') ?? '';
      expect(relayed).toBe(location);
      expect(new URL(relayed, `https://freeinference.org${path}`).origin).toBe(
        'https://freeinference.org',
      );
    },
  );

  // One that names an internal host outside the prefix is not relayed either:
  // the browser would be shown that name, which resolves nowhere, or through a
  // DNS search domain on some other host of the visitor's network. It becomes
  // a path on the console's origin, where the agent could send the visitor
  // anyway, its leading slashes made one.
  it.each([
    ['/agents/login', 'http://agent-web:3000//evil.example/x', '/evil.example/x'],
    ['/agents/login', 'http://agent-web:9999/agents/..//evil.example/', '/evil.example/'],
    ['/agents/login', '//agent-web:3000//evil.example/x?y=1', '/evil.example/x?y=1'],
    ['/agents/login', '/\\agent-web/elsewhere', '/elsewhere'],
    ['/agents/login', 'http://agent-web:3000/elsewhere#top', '/elsewhere#top'],
    [
      '/agents/api/v1/jobs/job-1',
      'http://agent-web:3000/agents/..//evil.example/',
      '/evil.example/',
    ],
  ])(
    'turns a redirect from %s to %s, which names an internal host, into %s on the console',
    async (path, location, expected) => {
      stubFetch(() => new Response(null, { status: 303, headers: { location } }));

      const response = await GET(request(path));

      const folded = response.headers.get('location') ?? '';
      expect(folded).toBe(expected);
      expect(new URL(folded, `https://freeinference.org${path}`).origin).toBe(
        'https://freeinference.org',
      );
    },
  );

  it('never folds the web app’s base path into an address on another site', async () => {
    vi.stubEnv('AGENT_WEB_INTERNAL_URL', 'http://agent-web:3000/base');
    stubFetch(
      () => new Response(null, { status: 303, headers: { location: '/base//evil.example/' } }),
    );

    const response = await GET(request('/agents/login'));

    expect(response.headers.get('location')).toBe('/base//evil.example/');
  });

  it('turns the web app’s base path, named with its host, into a path on the console', async () => {
    vi.stubEnv('AGENT_WEB_INTERNAL_URL', 'http://agent-web:3000/base');
    stubFetch(
      () =>
        new Response(null, {
          status: 303,
          headers: { location: 'http://agent-web:3000/base//evil.example/' },
        }),
    );

    const response = await GET(request('/agents/login'));

    expect(response.headers.get('location')).toBe('/evil.example/');
  });

  it('leaves a web app redirect elsewhere on the console alone', async () => {
    stubFetch(() => new Response(null, { status: 307, headers: { location: '/login?next=1' } }));

    const response = await GET(request('/agents/login'));

    expect(response.headers.get('location')).toBe('/login?next=1');
  });

  it('passes the first SSE chunk through before the delayed second chunk exists', async () => {
    vi.useFakeTimers();
    const encoder = new TextEncoder();
    stubFetch(
      () =>
        new Response(
          new ReadableStream({
            start(controller) {
              controller.enqueue(encoder.encode('event: output\ndata: first\n\n'));
              setTimeout(() => {
                controller.enqueue(encoder.encode('event: output\ndata: second\n\n'));
                controller.close();
              }, 100);
            },
          }),
          { headers: { 'content-type': 'text/event-stream' } },
        ),
    );

    const response = await GET(request('/agents/api/v1/jobs/job-1/events'));
    const reader = response.body!.getReader();
    const first = await reader.read();

    expect(new TextDecoder().decode(first.value)).toBe('event: output\ndata: first\n\n');

    let secondArrived = false;
    const secondRead = reader.read().then((value) => {
      secondArrived = true;
      return value;
    });
    await vi.advanceTimersByTimeAsync(99);
    expect(secondArrived).toBe(false);
    await vi.advanceTimersByTimeAsync(1);
    const second = await secondRead;
    expect(new TextDecoder().decode(second.value)).toBe('event: output\ndata: second\n\n');
  });
});
