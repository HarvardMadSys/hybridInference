/**
 * What a browser makes of a response the console relays from an app it serves
 * on its own origin -- pgAdmin under /pgadmin, the agent under /agents -- for
 * the tests of both proxies.
 */

/** A service worker that would answer for every page in its scope. */
export const WORKER_SCRIPT = 'self.addEventListener("fetch", () => {});';

/**
 * The widest scope a browser lets a service worker claim when its script is
 * served at `scriptPath` in `response`, as the Service Workers spec computes
 * it: the `Service-Worker-Allowed` value, resolved against the script's URL,
 * or without one the script's own directory. A registration for any scope
 * outside it is refused.
 */
export function widestWorkerScope(scriptPath: string, response: Response): string {
  const script = new URL(scriptPath, 'https://console.example');
  return new URL(response.headers.get('service-worker-allowed') ?? './', script).pathname;
}

/**
 * Response headers that act on the whole origin, beyond the app's own paths,
 * each with a value that would hurt the console: clear its session, report the
 * address of every page asked for to a collector elsewhere, or change how the
 * browser reaches the host.
 */
export const ORIGIN_WIDE_HEADERS: Readonly<Record<string, string>> = {
  'alt-svc': 'h2="alt.example:443"; ma=2592000',
  'clear-site-data': '"cookies", "storage"',
  nel: '{"report_to":"default","max_age":31536000,"include_subdomains":true,"success_fraction":1.0}',
  'report-to':
    '{"group":"default","max_age":31536000,"endpoints":[{"url":"https://collector.example/r"}]}',
  'strict-transport-security': 'max-age=0',
};

/**
 * An app's own `X-Frame-Options`, the one the console relays in its place, and
 * the Content-Security-Policy the console adds to match. A browser enforces
 * only `DENY` and `SAMEORIGIN`, in any case. It ignores any other value, and
 * some lists of several values, and lets any site frame a response that sends
 * one, so the console sends `SAMEORIGIN` instead.
 */
export const FRAMING: ReadonlyArray<readonly [sent: string, relayed: string, policy: string]> = [
  ['DENY', 'DENY', "frame-ancestors 'none'"],
  ['Deny', 'DENY', "frame-ancestors 'none'"],
  ['SAMEORIGIN', 'SAMEORIGIN', "frame-ancestors 'self'"],
  ['sameorigin', 'SAMEORIGIN', "frame-ancestors 'self'"],
  ['ALLOWALL', 'SAMEORIGIN', "frame-ancestors 'self'"],
  ['ALLOW-FROM https://partner.example', 'SAMEORIGIN', "frame-ancestors 'self'"],
  ['', 'SAMEORIGIN', "frame-ancestors 'self'"],
  [
    'ALLOW-FROM https://a.example, ALLOW-FROM https://b.example',
    'SAMEORIGIN',
    "frame-ancestors 'self'",
  ],
  // A browser keeps the no-break space, and so ignores the value as sent.
  ['DENY\u00a0', 'DENY', "frame-ancestors 'none'"],
];

/**
 * An app's own Content-Security-Policy that lets any site frame it. A browser
 * obeys its `frame-ancestors` in place of `X-Frame-Options`.
 */
export const FRAMEABLE_POLICY = "default-src 'self'; frame-ancestors *";
