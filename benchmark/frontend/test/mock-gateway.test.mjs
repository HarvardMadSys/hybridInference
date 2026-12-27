import assert from 'node:assert/strict';
import test from 'node:test';
import { startMockGateway } from '../common/mock-gateway.mjs';
import { routing } from '../fixtures/admin-routing.mjs';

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
