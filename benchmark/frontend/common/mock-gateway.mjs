import { once } from 'node:events';
import { createServer } from 'node:http';
import { json } from 'node:stream/consumers';
import { setTimeout as delay } from 'node:timers/promises';
import {
  routing,
  routingSnapshot,
  routingStress,
  routingStressSnapshot,
} from '../fixtures/admin-routing.mjs';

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
const reasoningPresetPath = '/admin/routing/reasoning-effort-preset';
const openRouterProvidersPath = '/admin/routing/openrouter-providers';
const providerKeysPath = '/admin/provider-keys';
const encode = (value) => Buffer.from(JSON.stringify(value));

const defaultOpenRouterProviders = [
  { provider: 'deepinfra', label: 'DeepInfra' },
  { provider: 'together', label: 'Together' },
  { provider: 'fireworks', label: 'Fireworks' },
];

// Generate and serialize snapshot states outside the timed path. A trial only
// switches the active snapshot, so no previous save can leak into a later run.
function responses(fixture, saved) {
  const isStress = fixture === 'admin-routing-stress';
  const { all, weights } = isStress ? routingStressSnapshot() : routingSnapshot(saved);
  const saveWeight = isStress
    ? null
    : `PUT ${weightList}/${routing.model}/${encodeURIComponent(routing.targetEndpoint)}`;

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
    [
      'GET /admin/routing/offload-routes',
      { queue_enabled: false, max_wait_seconds: 60, offload_routes: [] },
    ],
    [`GET ${routeList}`, all],
    [`GET ${weightList}`, { routes: weights }],
  ]);

  if (saveWeight) {
    entries.set(
      saveWeight,
      weights.find((row) => row.endpoint_id === routing.targetEndpoint),
    );
  }
  for (const model_id of new Set(all.routes.map((row) => row.model_id))) {
    const routes = all.routes.filter((row) => row.model_id === model_id);
    entries.set(`GET ${routeList}/${model_id}`, { ...all, model_id, strategy: 'fixed', routes });
  }
  return {
    saveWeight,
    data: new Map(Array.from(entries, ([key, value]) => [key, encode(value)])),
  };
}

async function waitDelay(ms, signal) {
  if (!ms || ms <= 0) return true;
  try {
    await delay(ms, undefined, { signal });
    return true;
  } catch (error) {
    if (error?.name === 'AbortError') return false;
    throw error;
  }
}

export async function startMockGateway({
  fixture = 'admin-routing',
  previewDelayMs = 250,
  openRouterDelayMs = 350,
  providerKeysDelayMs = 0,
} = {}) {
  if (fixture !== 'admin-routing' && fixture !== 'admin-routing-stress') {
    throw new Error(`Unsupported mock gateway fixture: ${fixture}`);
  }
  const isStress = fixture === 'admin-routing-stress';
  const initial = responses(fixture, false);
  const saved = isStress ? initial : responses(fixture, true);
  const saveWeight = initial.saveWeight;
  let state = initial.data;
  const requests = [];
  let generation = 0;
  let abort = new AbortController();

  const server = createServer(async (req, res) => {
    const reqGeneration = generation;
    const signal = abort.signal;
    const { pathname: path, searchParams } = new URL(req.url, 'http://127.0.0.1');
    const record = { method: req.method, path, status: 0, bytes: 0 };
    if (path === '/admin/nimbus/instances') record.modelId = searchParams.get('model_id');
    const key = `${req.method} ${path}`;

    let status = 404;
    let data;

    if (req.method === 'GET' && path === providerKeysPath) {
      const ok = await waitDelay(providerKeysDelayMs, signal);
      if (!ok) {
        if (!res.writableEnded) res.destroy();
        return;
      }
      const provider =
        searchParams.get('provider') || (isStress ? routingStress.editProvider : routing.siblingProvider);
      const keys = isStress
        ? [
            {
              id: `bench-key-${provider}`,
              provider,
              key_prefix: 'sk-bench',
              label: 'Benchmark key',
              source: 'database',
              status: 'active',
              created_at: '2026-01-01T00:00:00Z',
              min_role: 'user',
            },
          ]
        : [];
      status = 200;
      data = encode({ provider, keys });
    } else if (req.method === 'POST' && path === reasoningPresetPath) {
      const body = await json(req).catch(() => null);
      const modelId = typeof body?.provider_model_id === 'string' ? body.provider_model_id.trim() : '';
      const valid =
        body &&
        typeof body.provider === 'string' &&
        body.provider.trim().length > 0 &&
        modelId.length > 0 &&
        typeof body.base_url === 'string' &&
        body.base_url.trim().length > 0;
      if (!valid) {
        status = 400;
        data = encode({ detail: 'Invalid reasoning-effort-preset payload' });
      } else {
        const ok = await waitDelay(previewDelayMs, signal);
        if (!ok) {
          if (!res.writableEnded) res.destroy();
          return;
        }
        status = 200;
        data = encode({
          label: `Bench preset (${modelId})`,
          reasoning_effort_map: { high: 'high', low: 'low' },
        });
      }
    } else if (req.method === 'GET' && path === openRouterProvidersPath) {
      const modelId = searchParams.get('provider_model_id')?.trim() ?? '';
      if (!modelId) {
        status = 400;
        data = encode({ detail: 'Missing provider_model_id' });
      } else {
        const ok = await waitDelay(openRouterDelayMs, signal);
        if (!ok) {
          if (!res.writableEnded) res.destroy();
          return;
        }
        status = 200;
        data = encode({
          provider_model_id: modelId,
          providers: defaultOpenRouterProviders,
        });
      }
    } else {
      status = state.has(key) ? 200 : 404;
      if (saveWeight && key === saveWeight) {
        const body = await json(req).catch(() => null);
        if (body?.weight === 0) state = saved.data;
        else status = 400;
      }
      data =
        status === 200 ? state.get(key) : encode({ detail: `Unexpected fixture request: ${key}` });
    }

    record.status = status;
    record.bytes = data.length;
    if (reqGeneration === generation) requests.push(record);
    if (res.writableEnded || res.destroyed) return;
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
    fixture,
    requests,
    reset() {
      abort.abort();
      abort = new AbortController();
      generation += 1;
      state = initial.data;
      requests.length = 0;
    },
    close() {
      abort.abort();
      return new Promise((resolve, reject) =>
        server.close((err) => (err ? reject(err) : resolve())),
      );
    },
  };
}
