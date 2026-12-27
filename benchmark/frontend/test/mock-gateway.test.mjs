import assert from 'node:assert/strict';
import test from 'node:test';
import { startMockGateway } from '../common/mock-gateway.mjs';
import { routing, routingStress } from '../fixtures/admin-routing.mjs';

const routesPath = '/admin/routing/provider-routes';
const modelPath = `${routesPath}/${routing.model}`;
const weightPath = `/admin/routing/weights/${routing.model}/${encodeURIComponent(routing.targetEndpoint)}`;
const sibling = (rows) => rows.find((row) => row.endpoint_id === routing.siblingEndpoint);

test('a weight save changes the same coverage in both reads and resets between trials', async (t) => {
  const gateway = await startMockGateway();
  t.after(gateway.close);
  const read = async (path) => {
    const response = await fetch(gateway.url + path);
    assert.equal(response.status, 200);
    const body = await response.text();
    assert.equal(gateway.requests.at(-1).bytes, Buffer.byteLength(body));
    return JSON.parse(body).routes;
  };
  const before = await read(routesPath);
  assert.equal(before.length, routing.modelCount * routing.routesPerModel);
  assert.equal(sibling(before).model_reasoning_coverage.levels[0].cloud, 1);
  const write = await fetch(gateway.url + weightPath, { method: 'PUT', body: '{"weight":0}' });
  assert.equal((await write.json()).effective_weight, 0);
  const all = await read(routesPath);
  const model = await read(modelPath);
  assert.equal(model.length, routing.routesPerModel);
  assert.deepEqual(
    model,
    all.filter((row) => row.model_id === routing.model),
  );
  assert.equal(sibling(model).model_reasoning_coverage.levels[0].cloud, 0);
  assert.ok(gateway.requests[2].bytes > gateway.requests[3].bytes);
  gateway.reset();
  assert.equal(gateway.requests.length, 0);
  assert.deepEqual(await read(routesPath), before);
});

test('unknown requests and invalid writes cannot masquerade as a successful trial', async (t) => {
  const gateway = await startMockGateway();
  t.after(gateway.close);
  const unknown = await fetch(gateway.url + '/admin/unknown');
  assert.equal(unknown.status, 404);
  const invalid = await fetch(gateway.url + weightPath, { method: 'PUT', body: '{"weight":1}' });
  assert.equal(invalid.status, 400);
  const response = await fetch(gateway.url + modelPath);
  assert.equal(sibling((await response.json()).routes).model_reasoning_coverage.levels[0].cloud, 1);
  assert.deepEqual(
    gateway.requests.map((row) => row.status),
    [404, 400, 200],
  );
});

test('stress fixture exposes 40 models, 470 routes (80 on target, 10 on comparison) and async dialog endpoints', async (t) => {
  const gateway = await startMockGateway({
    fixture: 'admin-routing-stress',
    previewDelayMs: 30,
    openRouterDelayMs: 40,
  });
  t.after(gateway.close);

  const routesResp = await fetch(gateway.url + routesPath);
  assert.equal(routesResp.status, 200);
  const routesBody = await routesResp.json();
  assert.equal(routesBody.routes.length, 470);
  const byModel = new Map();
  for (const row of routesBody.routes) {
    byModel.set(row.model_id, (byModel.get(row.model_id) ?? 0) + 1);
  }
  assert.equal(byModel.size, 40);
  assert.equal(byModel.get(routingStress.model), 80);
  for (const [modelId, count] of byModel) {
    if (modelId !== routingStress.model) assert.equal(count, 10);
  }
  assert.equal(new Set(routesBody.routes.map((r) => r.endpoint_id)).size, 470);

  const keysResp = await fetch(gateway.url + '/admin/provider-keys?provider=openrouter');
  assert.equal(keysResp.status, 200);
  const keysBody = await keysResp.json();
  assert.equal(keysBody.provider, 'openrouter');
  assert.ok(keysBody.keys.length >= 1);

  const t0 = performance.now();
  const presetResp = await fetch(gateway.url + '/admin/routing/reasoning-effort-preset', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({
      provider: 'openrouter',
      provider_model_id: 'bench/bench-02-test',
      base_url: 'https://openrouter.ai/api/v1',
      openrouter_provider: null,
      model_route_path: `${routingStress.model}/${routingStress.editEndpoint}`,
    }),
  });
  assert.equal(presetResp.status, 200);
  assert.ok(performance.now() - t0 >= 20);
  const presetBody = await presetResp.json();
  assert.match(presetBody.label, /bench\/bench-02-test/);
  assert.deepEqual(presetBody.reasoning_effort_map, { high: 'high', low: 'low' });

  const badPreset = await fetch(gateway.url + '/admin/routing/reasoning-effort-preset', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ provider: 'openrouter' }),
  });
  assert.equal(badPreset.status, 400);

  const t1 = performance.now();
  const orResp = await fetch(
    gateway.url + '/admin/routing/openrouter-providers?provider_model_id=bench%2Fbench-02-test',
  );
  assert.equal(orResp.status, 200);
  assert.ok(performance.now() - t1 >= 30);
  const orBody = await orResp.json();
  assert.equal(orBody.provider_model_id, 'bench/bench-02-test');
  assert.ok(orBody.providers.length >= 2);

  const badOr = await fetch(gateway.url + '/admin/routing/openrouter-providers');
  assert.equal(badOr.status, 400);
});

test('gateway.reset cancels in-flight delayed requests without polluting the next trial', async (t) => {
  const gateway = await startMockGateway({
    fixture: 'admin-routing-stress',
    openRouterDelayMs: 500,
  });
  t.after(gateway.close);

  const inFlight = fetch(
    gateway.url + '/admin/routing/openrouter-providers?provider_model_id=bench%2Fslow',
  ).catch(() => null);
  await new Promise((resolve) => setTimeout(resolve, 25));
  gateway.reset();
  await inFlight;
  assert.equal(gateway.requests.length, 0);
});
