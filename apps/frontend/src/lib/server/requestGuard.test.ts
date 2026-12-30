// @vitest-environment node
import { once } from 'node:events';
import http from 'node:http';
import net, { type AddressInfo } from 'node:net';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import {
  headRefusal,
  installRequestGuard,
  MAX_COOKIES,
  MAX_QUERY_PARAMETERS,
} from './requestGuard';

const { emit } = http.Server.prototype;
const cookies = (count: number) => Array.from({ length: count }, (_, i) => `c${i}=1`).join('; ');
const query = (count: number) => Array(count).fill('a=1').join('&');

let server: http.Server;
let connections: net.Socket[];
let reached: string[];

beforeEach(async () => {
  connections = [];
  reached = [];
  server = http.createServer((request, response) => {
    reached.push(request.url ?? '');
    response.end('ok');
  });
  server.on('connection', (socket) => connections.push(socket));
  // Next listens for these as well.
  server.on('upgrade', (request) => reached.push(`upgrade ${request.url}`));
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
  // Next, too, calls the hook once its server is listening.
  installRequestGuard();
});

afterEach(async () => {
  http.Server.prototype.emit = emit;
  for (const socket of connections) socket.destroy();
  await new Promise((resolve) => server.close(resolve));
});

/** The answer to one request. This end stays open, so the server has to close the connection. */
async function send(path: string, headers: string[] = []): Promise<string> {
  const { port } = server.address() as AddressInfo;
  const client = net.connect({ port, host: '127.0.0.1', allowHalfOpen: true });
  let answer = '';
  client.on('data', (chunk) => (answer += chunk));
  client.write([`GET ${path} HTTP/1.1`, 'Host: x', ...headers, '', ''].join('\r\n'));
  await once(client, 'end');
  await vi.waitFor(() => expect(connections.at(-1)?.destroyed).toBe(true));
  client.destroy();
  return answer;
}

describe('the request guard', () => {
  it('counts parameters and cookies up to their limits', () => {
    expect(headRefusal('/login', undefined)).toBeNull();
    expect(headRefusal(`/login?${query(MAX_QUERY_PARAMETERS)}`, cookies(MAX_COOKIES))).toBeNull();
    expect(headRefusal(`/login?${query(MAX_QUERY_PARAMETERS + 1)}`, undefined)?.status).toBe(414);
    expect(headRefusal('/login', cookies(MAX_COOKIES + 1))?.status).toBe(431);
    // An `&` before the query is part of the path.
    expect(headRefusal(`/${'&'.repeat(MAX_QUERY_PARAMETERS + 1)}`, undefined)).toBeNull();
  });

  it('answers a request over a limit, and does not pass it on', async () => {
    const long = await send(`/v1/x?${query(MAX_QUERY_PARAMETERS + 1)}`);
    expect(long).toMatch(/^HTTP\/1\.1 414 /);
    expect(long).toContain('at most 512 query parameters');

    // Browsers send one Cookie line, HTTP/2 proxies may send several.
    const lines = [cookies(MAX_COOKIES), 'one=more'].map((line) => `Cookie: ${line}`);
    const many = await send('/healthz', lines);
    expect(many).toMatch(/^HTTP\/1\.1 431 /);
    expect(many).toContain('at most 256 cookies');

    expect(reached).toEqual([]);
  });

  it('passes every other request on', async () => {
    const path = `/v1/x?${query(MAX_QUERY_PARAMETERS)}`;
    const answer = await send(path, [`Cookie: ${cookies(MAX_COOKIES)}`, 'Connection: close']);
    expect(answer).toMatch(/^HTTP\/1\.1 200 /);
    expect(reached).toEqual([path]);
  });

  it('refuses a WebSocket and closes its connection', async () => {
    const answer = await send('/v1/x', ['Connection: Upgrade', 'Upgrade: websocket']);
    expect(answer).toMatch(/^HTTP\/1\.1 404 /);
    expect(reached).toEqual([]);
  });

  it('is there once however often it is installed', () => {
    const installed = http.Server.prototype.emit;
    installRequestGuard();
    expect(http.Server.prototype.emit).toBe(installed);
  });
});
