/**
 * A proxied app's response, as the console relays it to the browser.
 *
 * pgAdmin (`/pgadmin`) and the agent web app (`/agents`) are served on the
 * console's origin, so whatever either one serves runs with the authority of
 * the console session open in that browser: a script on one of its pages can
 * mint the console's access tokens. Each app sets its own security headers and
 * keeps them -- pgAdmin, for one, frames its own panels -- in place of the ones
 * next.config.js gives the console's pages. This closes the gaps an app may
 * leave, and keeps to the console the headers that would reach past the app's
 * own paths. Only a separate origin removes the shared authority, which is why
 * the agent is best served on its own hostname (`AGENT_PUBLIC_URL`).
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
 * - A response that sets no `X-Content-Type-Options` gets `nosniff`, so a file
 *   served with no type, or a wrong one, is never sniffed into a page; one that
 *   sets no `X-Frame-Options` gets `SAMEORIGIN`, so only this origin may frame
 *   it. An app that sets either keeps its own.
 */
export function guardProxiedAppHeaders(headers: Headers, pathname: string, prefix: string): void {
  for (const name of ORIGIN_WIDE_HEADERS) headers.delete(name);
  headers.set('service-worker-allowed', serviceWorkerScopeLimit(pathname, prefix));
  if (!headers.has('x-content-type-options')) headers.set('x-content-type-options', 'nosniff');
  if (!headers.has('x-frame-options')) headers.set('x-frame-options', 'SAMEORIGIN');
}

/**
 * Whether a path the console folded out of an app's redirect may replace the
 * app's own Location: only one under `prefix`, the app's public prefix.
 *
 * Folding resolves the app's Location, dot segments included, and resolving
 * can leave a path that starts with two slashes, or a slash and a backslash:
 * `/pgadmin/..//evil.example/` becomes `//evil.example/`. A browser reads that
 * as an address on another site, although the Location the app sent stayed on
 * this one. A path like that, or any other outside the prefix, is not folded;
 * the app's Location is relayed as it was.
 */
export function staysUnderPrefix(path: string, prefix: string): boolean {
  if (/^[/\\]{2}/.test(path)) return false;
  return path === prefix || path.startsWith(`${prefix}/`);
}
