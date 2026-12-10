/**
 * The console's own cookies, as the console's proxies see them.
 *
 * FastAPI issues a long-lived refresh cookie on `/`, so the browser attaches it
 * to every same-origin request — including the ones a route handler relays to
 * another service. That cookie mints console access tokens; no service behind a
 * proxy has a use for it, and each one that receives it is one more place it
 * can be logged or leaked. Server-only: the name comes from the runtime
 * environment, which the browser bundle never sees.
 *
 * The gateway names the cookie after `REFRESH_TOKEN_COOKIE_NAME` with the
 * strongest prefix its own cookie settings allow (serving/auth/cookies.py):
 * `__Host-refresh_token` behind HTTPS without `COOKIE_DOMAIN`,
 * `__Secure-refresh_token` with it, `refresh_token` over plain http. The
 * console cannot see those settings, so it treats every spelling as the
 * session cookie, and the name a browser may still hold from an earlier
 * release too.
 *
 * The other direction matters as much. pgAdmin and the agent web app are served
 * on this origin, so a cookie either one sets is a cookie of this origin: one
 * named like the console's replaces it (a session swapped for someone else's,
 * or cleared), and one on `/` rides along on every console and API request.
 * `scopeProxiedSetCookie` keeps an app's cookies to the app.
 */
import { LOCALE_COOKIE } from '@/lib/i18n/choice';

/** The deployment's session cookie name (`REFRESH_TOKEN_COOKIE_NAME`). */
function configuredSessionName(): string {
  return process.env.REFRESH_TOKEN_COOKIE_NAME || 'refresh_token';
}

/** Cookie name prefixes, which browsers match without regard to case. */
const NAME_PREFIXES = ['__Host-', '__Secure-'];

/** `name` without its `__Host-` or `__Secure-` prefix. */
function unprefixed(name: string): string {
  const prefix = NAME_PREFIXES.find((p) => name.toLowerCase().startsWith(p.toLowerCase()));
  return prefix ? name.slice(prefix.length) : name;
}

/** The stems the gateway's cookie names are built on: the default's and the deployment's. */
function cookieStems(): Set<string> {
  return new Set(['refresh_token', unprefixed(configuredSessionName())]);
}

/**
 * Session cookies issued by FastAPI: each stem with each prefix the gateway
 * may give it, or none, and the configured name as written.
 */
export function consoleSessionCookieNames(): Set<string> {
  const names = new Set([configuredSessionName()]);
  for (const stem of cookieStems()) {
    for (const prefix of ['', ...NAME_PREFIXES]) names.add(`${prefix}${stem}`);
  }
  return names;
}

/**
 * The gateway's other cookies on this origin, each named after the session
 * cookie without its prefix (serving/auth/cookies.py): the device cookie
 * (serving/utils/device_cookie.py) and single sign-on's flow and link cookies
 * (serving/servers/routers/sso_routes.py). Those take `__Host-` or `__Secure-`
 * as the deployment's cookie settings allow, which the console cannot see, so
 * every spelling is listed.
 */
function gatewayCookieNames(): string[] {
  const names: string[] = [];
  for (const stem of cookieStems()) {
    names.push(`${stem}_device`);
    for (const prefix of ['', ...NAME_PREFIXES]) {
      for (const purpose of ['login', 'reauth', 'link']) {
        names.push(`${prefix}${stem}_sso_flow_${purpose}`);
      }
      names.push(`${prefix}${stem}_sso_link`);
    }
  }
  return names;
}

/**
 * Return a Cookie header without the console session and the gateway's other
 * cookies, or null if nothing remains. Single sign-on's are kept on `/` where
 * the deployment allows `__Host-`, so they reach the proxied apps as well.
 */
export function withoutConsoleSession(cookie: string | null): string | null {
  if (!cookie) return null;
  const gatewayCookies = new Set([...consoleSessionCookieNames(), ...gatewayCookieNames()]);
  const kept = cookie
    .split(';')
    .map((part) => part.trim())
    .filter((part) => {
      const separator = part.indexOf('=');
      const name = (separator === -1 ? part : part.slice(0, separator)).trim();
      return part.length > 0 && !gatewayCookies.has(name);
    });
  return kept.length > 0 ? kept.join('; ') : null;
}

/**
 * Every cookie the console and its gateway set on this origin, lower-cased:
 * the session (every spelling, as above), the gateway's other cookies, and the
 * reader's language.
 */
function consoleOwnedCookieNames(): Set<string> {
  return new Set(
    [...consoleSessionCookieNames(), ...gatewayCookieNames(), LOCALE_COOKIE].map((name) =>
      name.toLowerCase(),
    ),
  );
}

/** `__Host-` cookies must keep `Path=/`; a browser rejects one that does not. */
const HOST_PREFIX = '__host-';

function withinPrefix(path: string, prefix: string): boolean {
  return path === prefix || path.startsWith(`${prefix}/`);
}

/**
 * A proxied app's `Set-Cookie`, confined to the app, or null to drop it.
 *
 * - A cookie named like one of the console's is dropped, whatever its path: an
 *   app behind a proxy has no business setting, replacing or clearing those.
 *   So is a nameless one, which some browsers match against any name.
 * - `Domain` is removed, so the cookie stays on this host and never spreads to
 *   sibling subdomains.
 * - `Path` is narrowed to `pathPrefix` unless it already lies inside it, so the
 *   cookie is not sent with the console's own or the gateway's requests.
 *
 * The one exception is a `__Host-` cookie, which browsers accept only with
 * `Path=/`: narrowing it would discard it, and with it the agent's sign-in.
 * Its path is left alone. Its name cannot be one of the console's, which the
 * first rule already guarantees, and the prefix itself forbids `Domain`.
 */
export function scopeProxiedSetCookie(setCookie: string, pathPrefix: string): string | null {
  const [pair, ...attributes] = setCookie.split(';');
  const separator = pair.indexOf('=');
  const name = (separator === -1 ? '' : pair.slice(0, separator)).trim();
  if (!name || consoleOwnedCookieNames().has(name.toLowerCase())) return null;

  const kept: string[] = [];
  let path: string | null = null;
  for (const raw of attributes) {
    const attribute = raw.trim();
    if (!attribute) continue;
    const equals = attribute.indexOf('=');
    const key = (equals === -1 ? attribute : attribute.slice(0, equals)).trim().toLowerCase();
    if (key === 'domain') continue;
    if (key === 'path') {
      // The last Path attribute is the one a browser applies.
      path = equals === -1 ? '' : attribute.slice(equals + 1).trim();
      continue;
    }
    kept.push(attribute);
  }

  if (name.toLowerCase().startsWith(HOST_PREFIX)) {
    if (path !== null) kept.unshift(`Path=${path}`);
  } else {
    kept.unshift(`Path=${path !== null && withinPrefix(path, pathPrefix) ? path : pathPrefix}`);
  }
  return [pair.trim(), ...kept].join('; ');
}
