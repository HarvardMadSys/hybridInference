/**
 * Answers, in front of Next, the requests Next should not see:
 *
 * - more than MAX_COOKIES cookies (431) or MAX_QUERY_PARAMETERS query
 *   parameters (414), so that no single request keeps the one thread that
 *   also relays everybody else's responses;
 * - a request to change protocol, such as a WebSocket's (404). Nothing here
 *   serves one, and Next answers some of them not at all.
 *
 * It has to be on Node's server. The middleware runs for the console's pages
 * alone (src/middleware.ts), and a route handler that refused would save
 * nothing: Next reads the query before it runs and the cookies after it.
 */
import http from 'node:http';
import type { Duplex } from 'node:stream';

/** Chrome and Firefox keep at most 180 cookies for one site. */
export const MAX_COOKIES = 256;
/** The console's own longest query names 200 accounts (`user_ids`, src/lib/api/admin.ts). */
export const MAX_QUERY_PARAMETERS = 512;

type Refusal = { status: 414 | 431; reason: string };

/** Whether `text` has more than `limit` parts, reading no further than that takes. */
function hasMoreParts(limit: number, text: string, separator: string): boolean {
  let at = -1;
  for (let part = 1; part <= limit; part += 1) {
    at = text.indexOf(separator, at + 1);
    if (at === -1) return false;
  }
  return true;
}

/** Why a request with this address and `Cookie` header is refused, if it is. */
export function headRefusal(url: string, cookie: string | undefined): Refusal | null {
  const query = url.indexOf('?');
  if (query !== -1 && hasMoreParts(MAX_QUERY_PARAMETERS, url.slice(query), '&')) {
    return { status: 414, reason: `at most ${MAX_QUERY_PARAMETERS} query parameters` };
  }
  if (cookie && hasMoreParts(MAX_COOKIES, cookie, ';')) {
    return { status: 431, reason: `at most ${MAX_COOKIES} cookies` };
  }
  return null;
}

function refuse(response: http.ServerResponse, { status, reason }: Refusal): void {
  response.writeHead(status, {
    'cache-control': 'no-store',
    connection: 'close',
    'content-type': 'text/plain; charset=utf-8',
  });
  response.end(`A request may have ${reason}.\n`);
}

function refuseUpgrade(socket: Duplex): void {
  // Node leaves this socket's errors to us, and its caller may have gone.
  socket.on('error', () => {});
  // Answered before it is closed: a proxy in front would report a server that
  // closes without an answer as a failed one.
  socket.write('HTTP/1.1 404 Not Found\r\nConnection: close\r\nContent-Length: 0\r\n\r\n');
  socket.destroy();
}

const { emit } = http.Server.prototype;

function guardedEmit(this: http.Server, event: string | symbol, ...args: unknown[]): boolean {
  if (event === 'request') {
    const [request, response] = args as [http.IncomingMessage, http.ServerResponse];
    const refusal = headRefusal(request.url ?? '', request.headers.cookie);
    if (refusal) {
      refuse(response, refusal);
      return true;
    }
  } else if (event === 'upgrade') {
    refuseUpgrade(args[1] as Duplex);
    return true;
  }
  return Reflect.apply(emit, this, [event, ...args]);
}

/**
 * Puts this in front of every HTTP server of the process. On the prototype,
 * because Next's own is listening by now and is not handed to the hook.
 */
export function installRequestGuard(): void {
  http.Server.prototype.emit = guardedEmit as typeof emit;
}
