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
