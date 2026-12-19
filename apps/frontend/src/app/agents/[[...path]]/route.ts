import { NextResponse, type NextRequest } from 'next/server';
import { scopeProxiedSetCookie, withoutConsoleSession } from '@/lib/utils/consoleSessionCookie';
import {
  guardProxiedAppHeaders,
  onThisOrigin,
  pointsAtHost,
  staysUnderPrefix,
} from '@/lib/utils/proxiedAppResponse';

const WEB_PREFIX = '/agents';
const API_PREFIX = '/agents/api';

const HOP_BY_HOP_HEADERS = new Set([
  'connection',
  'keep-alive',
  'proxy-authenticate',
  'proxy-authorization',
  'proxy-connection',
  'te',
  'trailer',
  'transfer-encoding',
  'upgrade',
]);

const REQUEST_ONLY_HEADERS = new Set(['content-length', 'host']);
const RESPONSE_ONLY_HEADERS = new Set(['content-encoding', 'content-length']);

type RouteTarget = {
  base: URL;
  publicPrefix: typeof API_PREFIX | typeof WEB_PREFIX;
  upstreamPath: string;
};

type RuntimeTargets = {
  web: URL;
  api: URL;
};

function unavailable(status: 404 | 502): NextResponse {
  return new NextResponse(status === 404 ? 'Not found.' : 'Agent service is not reachable.', {
    status,
    headers: {
      'cache-control': 'no-store',
      'content-type': 'text/plain; charset=utf-8',
    },
  });
}

function configuredTargets(): { web: string; api: string } | null {
  const web = process.env.AGENT_WEB_INTERNAL_URL?.trim();
  const api = process.env.AGENT_CONTROL_PLANE_INTERNAL_URL?.trim();
  return web && api ? { web, api } : null;
}

function parseHttpTarget(raw: string): URL {
  const target = new URL(raw);
  if (target.protocol !== 'http:' && target.protocol !== 'https:') {
    throw new TypeError('Agent target must use HTTP or HTTPS.');
  }
  target.hash = '';
  target.search = '';
  target.pathname = target.pathname.replace(/\/+$/, '') || '/';
  return target;
}

function basePath(target: URL): string {
  return target.pathname === '/' ? '' : target.pathname;
}

function joinTarget(base: URL, pathname: string, search: string): URL {
  const target = new URL(base);
  target.pathname = `${basePath(base)}${pathname}` || '/';
  target.search = search;
  return target;
}

/**
 * Control-plane routes that only a Cloud Agent server (a Host) calls:
 * registration, heartbeats, claims and each job's calls. A Host reaches them
 * through its own tunnel to the control plane, never through this proxy, so
 * the console refuses them as Cloud Agent's own edge does.
 */
const HOST_ONLY_API_PATH = /^\/v1\/agent\/(?:worker|host|hosts)(?:\/|$)/;

/**
 * Whether the control plane would route this path to a Host-only route.
 *
 * `nextUrl.pathname` keeps percent-escapes, and the control plane decodes the
 * path once before it routes, so `%77orker` or `worker%2Fclaim` would reach a
 * worker route. Each escape is decoded on its own, so a malformed one elsewhere
 * cannot stop the rest from being decoded. The path is also checked with
 * backslashes read as slashes and empty, `.` and `..` segments resolved. That
 * is done by hand: parsed as a URL, a decoded `?` or `#` would end the path
 * and a leading `\` would turn it into a host.
 */
function isHostOnlyApiPath(apiPath: string): boolean {
  const decoded = apiPath.replace(/%([0-9a-f]{2})/gi, (_, hex: string) =>
    String.fromCharCode(Number.parseInt(hex, 16)),
  );
  const segments: string[] = [];
  for (const segment of decoded.replace(/\\/g, '/').split('/')) {
    if (segment === '' || segment === '.') continue;
    if (segment === '..') segments.pop();
    else segments.push(segment);
  }
  const normalized = `/${segments.join('/')}`;
  return [decoded, normalized].some((path) => HOST_ONLY_API_PATH.test(path));
}

function routeTarget(request: NextRequest, targets: RuntimeTargets): RouteTarget | null {
  const { pathname } = request.nextUrl;

  if (pathname === API_PREFIX || pathname.startsWith(`${API_PREFIX}/`)) {
    const suffix = pathname.slice(API_PREFIX.length) || '/';
    if (isHostOnlyApiPath(suffix)) return null;
    return {
      base: targets.api,
      publicPrefix: API_PREFIX,
      upstreamPath: suffix,
    };
  }

  if (pathname === WEB_PREFIX || pathname.startsWith(`${WEB_PREFIX}/`)) {
    return {
      base: targets.web,
      publicPrefix: WEB_PREFIX,
      upstreamPath: pathname,
    };
  }

  return null;
}

function connectionHeaders(headers: Headers): Set<string> {
  return new Set(
    (headers.get('connection') || '')
      .split(',')
      .map((name) => name.trim().toLowerCase())
      .filter(Boolean),
  );
}

function requestHeaders(request: NextRequest): Headers {
  const headers = new Headers();
  const connectionScoped = connectionHeaders(request.headers);

  request.headers.forEach((value, name) => {
    const lower = name.toLowerCase();
    if (
      HOP_BY_HOP_HEADERS.has(lower) ||
      REQUEST_ONLY_HEADERS.has(lower) ||
      connectionScoped.has(lower) ||
      lower === 'forwarded' ||
      lower === 'x-forwarded-host' ||
      lower === 'x-forwarded-port' ||
      lower === 'x-forwarded-proto'
    ) {
      return;
    }
    headers.append(name, value);
  });

  // The Agent signs in through its own session cookie and never reads the
  // console's. Relaying that one would hand a service a credential that mints
  // console access tokens for whoever is signed in here.
  const cookie = withoutConsoleSession(request.headers.get('cookie'));
  if (cookie) {
    headers.set('cookie', cookie);
  } else {
    headers.delete('cookie');
  }

  const host = request.headers.get('host') || request.nextUrl.host;
  if (host) headers.set('x-forwarded-host', host);
  headers.set('x-forwarded-proto', request.nextUrl.protocol.replace(':', ''));
  headers.set(
    'x-forwarded-port',
    request.nextUrl.port || (request.nextUrl.protocol === 'https:' ? '443' : '80'),
  );
  return headers;
}

function stripBasePath(pathname: string, basePath: string): string {
  if (!basePath) return pathname;
  if (pathname === basePath) return '/';
  if (pathname.startsWith(`${basePath}/`)) return pathname.slice(basePath.length);
  return pathname;
}

function redirectTarget(
  redirect: URL,
  selected: RouteTarget,
  targets: RuntimeTargets,
): Pick<RouteTarget, 'base' | 'publicPrefix'> | null {
  const known = [
    { base: targets.web, publicPrefix: WEB_PREFIX },
    { base: targets.api, publicPrefix: API_PREFIX },
  ] as const;
  const exact = known.filter(({ base }) => redirect.origin === base.origin);
  if (exact.length === 1) return exact[0];
  if (exact.length > 1) {
    const pathMatches = exact.filter(({ base }) => {
      const path = basePath(base);
      return !path || redirect.pathname === path || redirect.pathname.startsWith(`${path}/`);
    });
    if (pathMatches.length > 0) {
      const longestLength = Math.max(...pathMatches.map(({ base }) => basePath(base).length));
      const longest = pathMatches.filter(({ base }) => basePath(base).length === longestLength);
      if (longest.length === 1) return longest[0];
    }
    return selected;
  }
  if (redirect.hostname === selected.base.hostname) return selected;

  const sameHostname = known.filter(({ base }) => redirect.hostname === base.hostname);
  return sameHostname.length === 1 ? sameHostname[0] : null;
}

function foldInternalRedirect(
  location: string,
  upstreamRequestUrl: URL,
  selected: RouteTarget,
  targets: RuntimeTargets,
): string | null {
  let redirect: URL;
  try {
    // A path-relative Location is relative to the resource that produced it,
    // not to the service root. Using the effective fetch URL preserves deep
    // paths such as `/agents/projects/42/` + `login`.
    redirect = new URL(location, upstreamRequestUrl);
  } catch {
    return null;
  }

  // Either service may redirect to the other, and a service may name itself on
  // a different internal port. None of those Docker addresses resolve in a
  // browser, so fold every known target back through its public prefix.
  const target = redirectTarget(redirect, selected, targets);
  if (!target) return null;

  const upstreamPath = stripBasePath(redirect.pathname, basePath(target.base));
  const publicPath =
    target.publicPrefix === API_PREFIX
      ? `${API_PREFIX}${upstreamPath === '/' ? '/' : upstreamPath}`
      : upstreamPath;
  const rest = `${redirect.search}${redirect.hash}`;
  // A path under that prefix replaces the Location as it is. Resolved, a
  // Location such as `/agents/..//evil.example/` would fold to
  // `//evil.example/`, which a browser reads as another site: see
  // staysUnderPrefix. Outside the prefix, a relative Location is left alone,
  // and resolves on the console's origin; one that names an internal host
  // becomes a path on that origin, its leading slashes made one, so the
  // browser is shown neither that name nor another site.
  if (staysUnderPrefix(publicPath, target.publicPrefix)) return `${publicPath}${rest}`;
  return pointsAtHost(location, redirect.hostname) ? `${onThisOrigin(publicPath)}${rest}` : null;
}

function responseHeaders(
  upstream: Response,
  publicPath: string,
  upstreamRequestUrl: URL,
  target: RouteTarget,
  targets: RuntimeTargets,
): Headers {
  const headers = new Headers();
  const connectionScoped = connectionHeaders(upstream.headers);

  upstream.headers.forEach((value, name) => {
    const lower = name.toLowerCase();
    if (
      HOP_BY_HOP_HEADERS.has(lower) ||
      RESPONSE_ONLY_HEADERS.has(lower) ||
      connectionScoped.has(lower) ||
      lower === 'set-cookie'
    ) {
      return;
    }
    headers.append(name, value);
  });

  // Both services' cookies stay under /agents and never replace the console's:
  // see scopeProxiedSetCookie. The control plane names paths from its own root,
  // which the browser never sees, so those land on /agents as well.
  for (const cookie of upstream.headers.getSetCookie()) {
    const scoped = scopeProxiedSetCookie(cookie, WEB_PREFIX);
    if (scoped) headers.append('set-cookie', scoped);
  }

  const location = headers.get('location');
  if (location) {
    const folded = foldInternalRedirect(location, upstreamRequestUrl, target, targets);
    if (folded) headers.set('location', folded);
  }

  // What the agent serves runs with the console session's authority. A service
  // worker it serves stays under the prefix of the service that served it.
  guardProxiedAppHeaders(headers, publicPath, target.publicPrefix);
  return headers;
}

async function handle(request: NextRequest): Promise<Response> {
  const configured = configuredTargets();
  if (!configured) return unavailable(404);

  let targets: RuntimeTargets;
  let target: RouteTarget;
  let url: URL;
  try {
    targets = { web: parseHttpTarget(configured.web), api: parseHttpTarget(configured.api) };
    const selected = routeTarget(request, targets);
    if (!selected) return unavailable(404);
    target = selected;
    url = joinTarget(target.base, target.upstreamPath, request.nextUrl.search);
  } catch {
    return unavailable(502);
  }

  const hasBody = request.method !== 'GET' && request.method !== 'HEAD' && request.body !== null;
  let upstream: Response;
  try {
    upstream = await fetch(url, {
      method: request.method,
      headers: requestHeaders(request),
      body: hasBody ? request.body : undefined,
      ...(hasBody ? { duplex: 'half' } : {}),
      redirect: 'manual',
      cache: 'no-store',
      signal: request.signal,
    } as RequestInit);
  } catch {
    return unavailable(502);
  }

  return new NextResponse(upstream.body, {
    status: upstream.status,
    headers: responseHeaders(upstream, request.nextUrl.pathname, url, target, targets),
  });
}

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

export {
  handle as GET,
  handle as HEAD,
  handle as POST,
  handle as PUT,
  handle as PATCH,
  handle as DELETE,
  handle as OPTIONS,
};
