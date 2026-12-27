import { once } from 'node:events';
import { createServer } from 'node:http';
import { json } from 'node:stream/consumers';
import { routing, routingSnapshot } from '../fixtures/admin-routing.mjs';

const admin = { id: 'operator', email: 'operator@example.test', is_admin: true, role: 'admin' };
// The console reads the subject and expiry locally. This is an inert test marker.
const identity = Buffer.from(JSON.stringify({ sub: admin.id, exp: 4102444800 })).toString(
  'base64url',
);
const site = {
  schema_version: 1,
  distribution: { id: 'bench', display_name: 'Benchmark', release: '' },
  site: { public_base_url: '', support_email: '' },
  features: { routers: ['fixed'], public_signup: false, rag: false },
  branding: null,
  setup: { required: false },
  configuration: { incomplete: false },
  accounting: { currency: 'USD' },
};

const routeList = '/admin/routing/provider-routes';
const weightList = '/admin/routing/weights';
const saveWeight = `PUT ${weightList}/${routing.model}/${encodeURIComponent(routing.targetEndpoint)}`;
const encode = (value) => Buffer.from(JSON.stringify(value));

// Generate and serialize both states outside the timed path. A trial only
// switches the active snapshot, so no previous save can leak into a later run.
function responses(saved) {
  const { all, weights } = routingSnapshot(saved);
  const entries = new Map([
    ['GET /site-config', site],
    ['POST /auth/refresh', { access_token: `fixture.${identity}.fake` }],
    ['GET /user/me', { ...admin, has_password: true, email_verified: true, locale: null }],
    [
      'GET /auth/accounts',
      {
        active_user_id: admin.id,
        max_accounts: 5,
        accounts: [{ ...admin, active: true, signed_in: true }],
      },
    ],
    [
      'GET /auth/two-factor',
      {
        enabled: true,
        required: true,
        session_verified: true,
        pending: false,
        recovery_codes_left: 5,
      },
    ],
    [
      'GET /admin/nimbus/instances',
      {
        epoch: 'fixture',
        revision: 1,
        strategy: 'fixed',
        instances: [],
        external_sockets: [],
        model: {
          active: false,
          remote_strategy: 'fixed',
          engines: [],
          cloud_ttft: null,
          cloud_max_input_tokens: null,
        },
      },
    ],
    ['GET /admin/provider-keys', { provider: routing.siblingProvider, keys: [] }],
    [
      'GET /admin/routing/offload-routes',
      { queue_enabled: false, max_wait_seconds: 60, offload_routes: [] },
    ],
    [`GET ${routeList}`, all],
    [`GET ${weightList}`, { routes: weights }],
    [saveWeight, weights.find((row) => row.endpoint_id === routing.targetEndpoint)],
  ]);
  for (const model_id of new Set(all.routes.map((row) => row.model_id))) {
    const routes = all.routes.filter((row) => row.model_id === model_id);
    entries.set(`GET ${routeList}/${model_id}`, { ...all, model_id, strategy: 'fixed', routes });
  }
  return new Map(Array.from(entries, ([key, value]) => [key, encode(value)]));
}

export async function startMockGateway() {
  const initial = responses(false);
  const saved = responses(true);
  let state = initial;
  const requests = [];
  const server = createServer(async (req, res) => {
    const { pathname: path, searchParams } = new URL(req.url, 'http://127.0.0.1');
    const record = { method: req.method, path, status: 0, bytes: 0 };
    if (path === '/admin/nimbus/instances') record.modelId = searchParams.get('model_id');
    requests.push(record);
    const key = `${req.method} ${path}`;
    let status = state.has(key) ? 200 : 404;
    if (key === saveWeight) {
      const body = await json(req).catch(() => null);
      if (body?.weight === 0) state = saved;
      else status = 400;
    }
    const data =
      status === 200 ? state.get(key) : encode({ detail: `Unexpected fixture request: ${key}` });
    record.status = status;
    record.bytes = data.length;
    res.writeHead(status, {
      'content-type': 'application/json',
      'content-length': data.length,
      'cache-control': 'no-store',
    });
    res.end(data);
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  return {
    url: `http://127.0.0.1:${server.address().port}`,
    requests,
    reset() {
      state = initial;
      requests.length = 0;
    },
    close() {
      return new Promise((resolve, reject) =>
        server.close((err) => (err ? reject(err) : resolve())),
      );
    },
  };
}
