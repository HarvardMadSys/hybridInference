import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { createServer } from 'node:net';
import { setTimeout as delay } from 'node:timers/promises';
import { fileURLToPath } from 'node:url';

const frontend = fileURLToPath(new URL('../../../apps/frontend/', import.meta.url));
const host = '127.0.0.1';

function deadline(signal, ms) {
  const timeout = AbortSignal.timeout(ms);
  return signal ? AbortSignal.any([signal, timeout]) : timeout;
}

// Run each tool in its own POSIX process group. Interrupting npm alone can
// leave its shell, Next or the build workers running in the same checkout.
async function launch(command, args, env, signal) {
  signal?.throwIfAborted();
  const child = spawn(command, args, {
    cwd: frontend,
    env: { ...process.env, NODE_ENV: 'production', NEXT_TELEMETRY_DISABLED: '1', ...env },
    stdio: ['ignore', 2, 2],
    detached: true,
  });
  await once(child, 'spawn');
  let timer;
  function killGroup(name) {
    try {
      process.kill(-child.pid, name);
    } catch (error) {
      if (error.code !== 'ESRCH') throw error;
    }
  }
  function stop() {
    if (timer || child.exitCode !== null || child.signalCode) return;
    killGroup('SIGTERM');
    timer = setTimeout(() => killGroup('SIGKILL'), 3000);
  }
  const exited = once(child, 'exit').finally(() => {
    signal?.removeEventListener('abort', stop);
    if (timer) {
      clearTimeout(timer);
      killGroup('SIGKILL');
    }
  });
  signal?.addEventListener('abort', stop, { once: true });
  if (signal?.aborted) stop();
  function close() {
    stop();
    return exited;
  }
  return { child, exited, close };
}

export async function buildFrontend(mockUrl, signal) {
  const url = new URL(mockUrl);
  if (!Number(url.port) || url.href !== `http://${host}:${url.port}/`) {
    throw new Error('Build requires a loopback mock gateway origin with a port');
  }
  // next.config.js compiles both rewrites and the server's gateway target.
  const env = {
    BACKEND_INTERNAL_URL: url.origin,
    NEXT_PUBLIC_API_BASE: '',
    NEXT_PUBLIC_BUILD_SHA: '',
    NEXT_PUBLIC_BUILD_TIMESTAMP: '',
    SITE_UI_DIR: '',
    SITE_UI_API: '',
  };
  const prepare = ['merge', 'manifest', 'check'].map((step) => [
    process.execPath,
    'scripts/site-ui/prepare-module.mjs',
    step,
    '--repo-root',
    '.',
    '--app',
    '.',
  ]);
  for (const [command, ...args] of [['npm', 'run', 'build'], ...prepare]) {
    const limit = deadline(signal, 15 * 60_000);
    const { exited } = await launch(command, args, env, limit);
    const [code, reason] = await exited;
    limit.throwIfAborted();
    if (code !== 0) throw new Error(`${[command, ...args].join(' ')} failed (${reason ?? code})`);
  }
}

export async function serveFrontend(signal) {
  signal?.throwIfAborted();
  // Next's standalone entry treats PORT=0 as the default port.
  const socket = createServer().listen(0, host);
  await once(socket, 'listening');
  const port = socket.address().port;
  await new Promise((resolve) => socket.close(resolve));
  const origin = `http://${host}:${port}`;
  const { child, close } = await launch(
    process.execPath,
    ['.next/standalone/server.js'],
    { PORT: String(port), HOSTNAME: host },
    signal,
  );
  const ready = deadline(signal, 30_000);
  try {
    while (true) {
      ready.throwIfAborted();
      if (child.exitCode !== null || child.signalCode) {
        throw new Error('Standalone frontend exited before /healthz was ready');
      }
      const response = await fetch(origin + '/healthz', {
        signal: deadline(ready, 1000),
        redirect: 'error',
      }).catch(() => null);
      if (response && response.ok && (await response.text()).trim() === 'ok') {
        return { origin, close };
      }
      await delay(100, undefined, { signal: ready });
    }
  } catch (error) {
    await close();
    throw error;
  }
}
