import assert from 'node:assert/strict';
import test from 'node:test';
import { buildFrontend, serveFrontend } from '../common/build-and-serve.mjs';

test('refuses to compile a nonlocal gateway or an API prefix into the benchmark', async () => {
  for (const target of ['https://example.org', 'http://127.0.0.1:8080/api']) {
    await assert.rejects(
      buildFrontend(target, AbortSignal.abort()),
      /loopback mock gateway origin/,
    );
  }
});

test('a cancelled run starts neither a build nor a standalone server', async () => {
  const signal = AbortSignal.abort(new Error('run cancelled'));
  await assert.rejects(buildFrontend('http://127.0.0.1:12345', signal), /run cancelled/);
  await assert.rejects(serveFrontend(signal), /run cancelled/);
});
