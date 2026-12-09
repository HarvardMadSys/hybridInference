/**
 * A proxied app's response, as the console relays it to the browser.
 *
 * pgAdmin (`/pgadmin`) and the agent web app (`/agents`) are served on the
 * console's origin, so whatever either one serves runs with the authority of
 * the console session open in that browser: a script on one of its pages can
 * mint the console's access tokens. Each app sets its own security headers and
 * keeps them -- pgAdmin, for one, frames its own panels -- in place of the ones
 * next.config.js gives the console's pages. This closes the gaps an app may
 * leave; only a separate origin removes the shared authority, which is why the
 * agent is best given its own (`AGENT_PUBLIC_URL`).
 */

/**
 * Finish the headers relayed from a proxied app, in place.
 *
 * - `Service-Worker-Allowed` is never relayed. It lets a service worker served
 *   from the app's path claim a wider scope, `/` included, where it would
 *   answer for every page of the console.
 * - A response that sets no `X-Content-Type-Options` gets `nosniff`, so a file
 *   served with no type, or a wrong one, is never sniffed into a page; one that
 *   sets no `X-Frame-Options` gets `SAMEORIGIN`, so only this origin may frame
 *   it. An app that sets either keeps its own.
 */
export function guardProxiedAppHeaders(headers: Headers): void {
  headers.delete('service-worker-allowed');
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
