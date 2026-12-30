// @vitest-environment node
import { afterEach, expect, it, vi } from 'vitest';

import { register } from './instrumentation';
import { installRequestGuard } from '@/lib/server/requestGuard';

vi.mock('@/lib/server/requestGuard', () => ({ installRequestGuard: vi.fn() }));

afterEach(() => {
  vi.unstubAllEnvs();
  vi.clearAllMocks();
});

it.each([
  { NODE_ENV: 'production', NEXT_RUNTIME: 'nodejs', installed: 1 },
  { NODE_ENV: 'production', NEXT_RUNTIME: 'edge', installed: 0 },
  { NODE_ENV: 'development', NEXT_RUNTIME: 'nodejs', installed: 0 },
])('guards the $NODE_ENV server in $NEXT_RUNTIME: $installed', async ({ installed, ...env }) => {
  for (const [name, value] of Object.entries(env)) vi.stubEnv(name, value);
  await register();
  expect(installRequestGuard).toHaveBeenCalledTimes(installed);
});
