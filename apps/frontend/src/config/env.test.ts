import { afterEach, describe, expect, it, vi } from 'vitest';

describe('frontend API base configuration', () => {
  afterEach(() => {
    vi.unstubAllEnvs();
    vi.resetModules();
  });

  it('preserves an explicit empty API base for same-origin requests', async () => {
    vi.stubEnv('NEXT_PUBLIC_API_BASE', '');

    const { config } = await import('./env');

    expect(config.apiBase).toBe('');
  });
});
