/**
 * A proxied app's response, as the console relays it to the browser.
 *
 * pgAdmin (`/pgadmin`) and the agent web app (`/agents`) are served on the
 * console's origin, so whatever either one serves runs with the authority of
 * the console session open in that browser: a script on one of its pages can
 * mint the console's access tokens. Each app sets its own security headers and
 * keeps them -- pgAdmin, for one, frames its own panels -- in place of the ones
 * next.config.js gives the console's pages. This closes the gaps an app may
 * leave, keeps MIME sniffing off whatever the app sends, and keeps to the
 * console the headers that would reach past the app's own paths. Only a
 * separate origin removes the shared authority, which is why the agent is best
 * served on its own hostname (`AGENT_PUBLIC_URL`).
 */

/**
 * Response headers whose effect outlasts the response and reaches the whole
 * origin, or the whole host, beyond the app's own paths. They are the
 * console's to send, never an app's:
 *
 * - `Clear-Site-Data` clears the site's cookies, storage and service workers,
 *   the console's session among them.
 * - `NEL` and `Report-To` choose where the browser reports on requests to the
 *   origin, with the address of every console page asked for.
 * - `Strict-Transport-Security` and `Alt-Svc` change how the browser reaches
 *   the host; `max-age=0` would delete the console's own HSTS policy.
 */
const ORIGIN_WIDE_HEADERS = [
  'alt-svc',
  'clear-site-data',
  'nel',
  'report-to',
  'strict-transport-security',
] as const;

/**
 * The widest scope a service worker served at `pathname` may claim: the
 * directory of its script, which is all a browser allows one by default, but
 * never above `prefix`. That limit is what matters at the bare prefix: the
 * directory of a script at `/agents` or `/pgadmin` is `/`, every page of the
 * console.
 */
export function serviceWorkerScopeLimit(pathname: string, prefix: string): string {
  const directory = pathname.slice(0, pathname.lastIndexOf('/') + 1);
  return directory.startsWith(`${prefix}/`) ? directory : `${prefix}/`;
}

/**
 * Finish the headers relayed from a proxied app, in place. `pathname` is the
 * path the browser asked for, `prefix` the app's public prefix.
 *
 * - `Service-Worker-Allowed` is always the console's own, from
 *   `serviceWorkerScopeLimit`; the app's is not relayed. A browser takes it in
 *   place of the script's directory, so no service worker the app serves, not
 *   even one at the bare prefix, can claim a page outside the prefix.
 * - The headers in ORIGIN_WIDE_HEADERS are not relayed.
 * - `X-Content-Type-Options` is always `nosniff`, in place of whatever the app
 *   sent, so a file served with no type, or a wrong one, is never sniffed into
 *   a page. `nosniff` is the header's only meaningful value: any other the app
 *   sends -- `none`, say, or `none, nosniff`, of which a browser reads the
 *   first -- leaves sniffing on.
 * - `X-Frame-Options` is `DENY` where the app sent `DENY`, in any case, and
 *   `SAMEORIGIN` otherwise: where the app sent `SAMEORIGIN`, as pgAdmin does to
 *   frame its own panels, sent none, or sent a value a browser does not
 *   enforce. A browser ignores `ALLOWALL`, `ALLOW-FROM`, an empty value and
 *   some lists of several values, and lets any site frame a response that
 *   sends one.
 * - A Content-Security-Policy of the console's own, `frame-ancestors 'none'`
 *   with `DENY` and `frame-ancestors 'self'` otherwise, follows the app's. A
 *   browser obeys a `frame-ancestors` directive in place of `X-Frame-Options`,
 *   so the app's own -- `frame-ancestors *`, say -- would otherwise decide
 *   alone; it enforces every policy a response sends, so the app's can narrow
 *   this one but never widen it. The rest of the app's policy is relayed as
 *   the app sent it.
 */
export function guardProxiedAppHeaders(headers: Headers, pathname: string, prefix: string): void {
  for (const name of ORIGIN_WIDE_HEADERS) headers.delete(name);
  headers.set('service-worker-allowed', serviceWorkerScopeLimit(pathname, prefix));
  headers.set('x-content-type-options', 'nosniff');
  // Written out rather than relayed: trim() also strips characters a browser
  // keeps, such as U+00A0, and a browser ignores a value they surround.
  const deny = headers.get('x-frame-options')?.trim().toLowerCase() === 'deny';
  headers.set('x-frame-options', deny ? 'DENY' : 'SAMEORIGIN');
  // Appended, not set: a comma starts another policy, and each is enforced.
  headers.append('content-security-policy', `frame-ancestors ${deny ? "'none'" : "'self'"}`);
}

/**
 * Whether a path the console folded out of an app's redirect may replace the
 * app's own Location as it is: only one under `prefix`, the app's public
 * prefix.
 *
 * Folding resolves the app's Location, dot segments included, and resolving
 * can leave a path that starts with two slashes, or a slash and a backslash:
 * `/pgadmin/..//evil.example/` becomes `//evil.example/`. A browser reads that
 * as an address on another site, although the Location the app sent stayed on
 * this one. Outside the prefix, a relative Location is relayed as the app sent
 * it, and resolves on the console's origin; one that names the app's internal
 * host becomes a path there instead (see pointsAtHost and onThisOrigin).
 */
export function staysUnderPrefix(path: string, prefix: string): boolean {
  if (/^[/\\]{2}/.test(path)) return false;
  return path === prefix || path.startsWith(`${prefix}/`);
}

/**
 * Whether a browser would read `location`, an app's Location as the app sent
 * it, as an address on `hostname`: an absolute or scheme-relative URL naming
 * that host, however it is spelled (`http://pgadmin/`, `//pgadmin/`,
 * `/\pgadmin/`). A relative Location names no host; it resolves on the
 * console's origin.
 */
export function pointsAtHost(location: string, hostname: string): boolean {
  try {
    // `.invalid` names no host, so only a Location that names one matches.
    return new URL(location, 'https://console.invalid/').hostname === hostname;
  } catch {
    return false;
  }
}

/**
 * `path` as an address on the console's own origin: its leading slashes and
 * backslashes, which a browser would read as the start of another host when
 * there are two, become one slash.
 *
 * For a redirect that names an app's internal host on a path outside the
 * app's prefix. Relayed, it would show the browser that name, which resolves
 * nowhere or, through a DNS search domain, somewhere else on the visitor's
 * network; as a path it stays on this origin, where the app could send the
 * visitor anyway with a relative Location.
 */
export function onThisOrigin(path: string): string {
  return `/${path.replace(/^[/\\]+/, '')}`;
}
