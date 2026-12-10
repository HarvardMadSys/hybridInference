import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { buildTimeSiteConfig } from './site-config';
import { SITE_CONFIG_ERROR_DIGEST, SiteConfigLoadError } from './site-config-error';
import { forgetRuntimeSiteConfig, loadRuntimeSiteConfig } from './site-config.server';

const runtimeDocument = {
  schema_version: 1,
  distribution: { id: 'runtime', display_name: 'Runtime Console', release: '1' },
  site: { public_base_url: 'https://runtime.example.test', support_email: '' },
  features: { routers: ['fixed'], public_signup: true, rag: false },
  branding: null,
  setup: { required: false },
  configuration: { incomplete: false },
  accounting: { currency: 'USD' },
};

describe('loadRuntimeSiteConfig', () => {
  beforeEach(() => {
    forgetRuntimeSiteConfig();
    vi.spyOn(console, 'error').mockImplementation(() => undefined);
    vi.stubEnv('AGENT_PUBLIC_URL', '');
    vi.stubEnv('OPENINFRA_PUBLIC_URL', '');
    vi.stubEnv('AGENT_WEB_INTERNAL_URL', '');
    vi.stubEnv('AGENT_CONTROL_PLANE_INTERNAL_URL', '');
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllEnvs();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it.each([404, 500, 503])(
    'rejects HTTP %i instead of enabling the build-time feature defaults',
    async (status) => {
      vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false, status }));

      await expect(loadRuntimeSiteConfig()).rejects.toMatchObject({
        message: `Runtime site configuration request returned HTTP ${status}.`,
        digest: SITE_CONFIG_ERROR_DIGEST,
      });
      expect(console.error).toHaveBeenCalledWith(expect.stringContaining(`HTTP ${status}`));
    },
  );

  it('rejects an invalid document instead of enabling the build-time feature defaults', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true, json: async () => ({}) }));

    await expect(loadRuntimeSiteConfig()).rejects.toThrow(SiteConfigLoadError);
  });

  it("keeps Next's fetch cache off and gives the runtime request a deadline", async () => {
    vi.stubEnv('BUILT_BACKEND_INTERNAL_URL', 'http://built-backend:9090/');
    vi.stubEnv('BACKEND_INTERNAL_URL', 'http://runtime-must-not-retarget:7070/');
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => runtimeDocument,
    });
    vi.stubGlobal('fetch', fetchMock);

    const resolved = await loadRuntimeSiteConfig();

    expect(resolved.distribution.id).toBe('runtime');
    expect(resolved.features.rag).toBe(false);
    expect(fetchMock).toHaveBeenCalledWith(
      'http://built-backend:9090/site-config',
      expect.objectContaining({
        cache: 'no-store',
        headers: { accept: 'application/json' },
      }),
    );
    expect(fetchMock.mock.calls[0]?.[1]?.signal).toBeInstanceOf(AbortSignal);
  });

  it('links to the local proxy when both private destinations exist', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({ ok: true, json: async () => runtimeDocument }),
    );
    vi.stubEnv('AGENT_WEB_INTERNAL_URL', 'http://agent-web:3000');
    vi.stubEnv('AGENT_CONTROL_PLANE_INTERNAL_URL', 'http://agent-api:8000');

    const resolved = await loadRuntimeSiteConfig();

    expect(resolved.features.agents).toBe(true);
    expect(resolved.agentsUrl).toBe('/agents');
    expect(JSON.stringify(resolved)).not.toContain('agent-web');
    expect(JSON.stringify(resolved)).not.toContain('agent-api');
  });

  it('shows the standalone agent without re-enabling the retired proxy', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({ ok: true, json: async () => runtimeDocument }),
    );
    vi.stubEnv('AGENT_PUBLIC_URL', 'https://agents.example.test/');

    const resolved = await loadRuntimeSiteConfig();

    expect(resolved.features.agents).toBe(true);
    expect(resolved.agentsUrl).toBe('https://agents.example.test/');
  });

  it('links OpenInfra to another deployment and turns its links on', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({ ok: true, json: async () => runtimeDocument }),
    );
    vi.stubEnv('OPENINFRA_PUBLIC_URL', ' https://prod.example.test/openinfra ');

    const resolved = await loadRuntimeSiteConfig();

    expect(resolved.features.openinfra).toBe(true);
    expect(resolved.openinfraUrl).toBe('https://prod.example.test/openinfra');
  });

  it('serves the local OpenInfra page when no other deployment is named', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({ ok: true, json: async () => runtimeDocument }),
    );

    const resolved = await loadRuntimeSiteConfig();

    expect(resolved.openinfraUrl).toBe('');
    expect(resolved.features.openinfra).toBe(false);
  });

  it.each(['http://prod.example.test/openinfra', 'https://user:pw@prod.example.test/openinfra'])(
    'ignores an OpenInfra address that is not a public HTTPS URL: %s',
    async (url) => {
      vi.stubGlobal(
        'fetch',
        vi.fn().mockResolvedValue({ ok: true, json: async () => runtimeDocument }),
      );
      vi.stubEnv('OPENINFRA_PUBLIC_URL', url);
      const warn = vi.spyOn(console, 'warn').mockImplementation(() => undefined);

      const resolved = await loadRuntimeSiteConfig();

      expect(resolved.openinfraUrl).toBe('');
      expect(JSON.stringify(resolved)).not.toContain(url);
      expect(warn).toHaveBeenCalledWith(
        'Ignoring OPENINFRA_PUBLIC_URL: expected an HTTPS URL without credentials.',
      );
    },
  );

  it('prefers the public address while a deployment still has proxy targets', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({ ok: true, json: async () => runtimeDocument }),
    );
    vi.stubEnv('AGENT_PUBLIC_URL', ' https://agents.example.test/workspace ');
    vi.stubEnv('AGENT_WEB_INTERNAL_URL', 'http://agent-web:3000');
    vi.stubEnv('AGENT_CONTROL_PLANE_INTERNAL_URL', 'http://agent-api:8000');

    const resolved = await loadRuntimeSiteConfig();

    expect(resolved.agentsUrl).toBe('https://agents.example.test/workspace');
    expect(JSON.stringify(resolved)).not.toContain('agent-web');
    expect(JSON.stringify(resolved)).not.toContain('agent-api');
  });

  it.each([
    'not a URL',
    'javascript:alert(1)',
    '//agents.example.test',
    'http://agents.example.test',
    'https://user:password@agents.example.test',
    'https://agents.example.test/path with spaces',
    'https://agents.example.test\\\\elsewhere',
  ])('does not publish an invalid public address: %s', async (url) => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({ ok: true, json: async () => runtimeDocument }),
    );
    vi.stubEnv('AGENT_PUBLIC_URL', url);
    vi.spyOn(console, 'warn').mockImplementation(() => undefined);

    const resolved = await loadRuntimeSiteConfig();

    expect(resolved.features.agents).toBe(false);
    expect(resolved.agentsUrl).toBe('');
    expect(JSON.stringify(resolved)).not.toContain(url);
  });

  it('keeps agents disabled when only one private destination exists', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({ ok: true, json: async () => runtimeDocument }),
    );
    vi.stubEnv('AGENT_WEB_INTERNAL_URL', 'http://agent-web:3000');
    vi.stubEnv('AGENT_CONTROL_PLANE_INTERNAL_URL', '');

    expect((await loadRuntimeSiteConfig()).features.agents).toBe(false);
  });

  it('reports network failures without logging sensitive connection details', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockRejectedValue(new Error('http://private-backend secret-key')),
    );

    await expect(loadRuntimeSiteConfig()).rejects.toMatchObject({
      message: 'Unable to connect to the runtime site configuration endpoint.',
      digest: SITE_CONFIG_ERROR_DIGEST,
    });
    expect(console.error).toHaveBeenCalledWith(
      'Unable to connect to the runtime site configuration endpoint.',
    );
    expect(JSON.stringify(vi.mocked(console.error).mock.calls)).not.toContain('private-backend');
    expect(JSON.stringify(vi.mocked(console.error).mock.calls)).not.toContain('secret-key');
  });

  it('reports invalid JSON without including response contents', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({
        ok: true,
        json: async () => {
          throw new SyntaxError('Unexpected secret-value in response');
        },
      }),
    );

    await expect(loadRuntimeSiteConfig()).rejects.toThrow(
      'Runtime site configuration response is not valid JSON.',
    );
    expect(JSON.stringify(vi.mocked(console.error).mock.calls)).not.toContain('secret-value');
  });

  it('accepts the valid neutral defaults without requiring custom operator settings', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({
        ok: true,
        json: async () => ({
          schema_version: 1,
          distribution: { id: 'neutral', display_name: '', release: '' },
          site: { public_base_url: '', support_email: '' },
          features: { routers: [], public_signup: null, rag: null },
          branding: null,
          setup: { required: false },
          configuration: { incomplete: false },
          accounting: { currency: 'USD' },
        }),
      }),
    );

    const resolved = await loadRuntimeSiteConfig();

    expect(resolved.distribution.id).toBe('neutral');
    expect(resolved.branding).toBe(buildTimeSiteConfig.branding);
    expect(resolved.features).toEqual(buildTimeSiteConfig.features);
    expect(console.error).not.toHaveBeenCalled();
  });

  it('loads the next successful request after a failure without caching the error or enabling closed features', async () => {
    const fetchMock = vi
      .fn()
      .mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({
          ...runtimeDocument,
          features: { routers: ['fixed'], public_signup: false, rag: false },
        }),
      });
    vi.stubGlobal('fetch', fetchMock);

    await expect(loadRuntimeSiteConfig()).rejects.toThrow(SiteConfigLoadError);
    const recovered = await loadRuntimeSiteConfig();

    expect(recovered.distribution.id).toBe('runtime');
    expect(recovered.features).toEqual({
      publicSignup: false,
      phoneAuth: false,
      rag: false,
      agents: false,
      publicStats: false,
      openinfra: false,
      organizations: true,
      researchConsent: false,
    });
    expect(recovered.agentsUrl).toBe('');
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it('aborts and rejects when the runtime request exceeds its deadline', async () => {
    vi.useFakeTimers();
    const fetchMock = vi.fn().mockImplementation((_url: string, init?: RequestInit) => {
      const signal = init?.signal;
      return new Promise((_resolve, reject) => {
        signal?.addEventListener('abort', () => reject(signal.reason), { once: true });
      });
    });
    vi.stubGlobal('fetch', fetchMock);

    const pending = loadRuntimeSiteConfig();
    const rejection = expect(pending).rejects.toThrow('timed out after 3000 ms');
    await vi.advanceTimersByTimeAsync(3_000);
    await rejection;

    expect(fetchMock.mock.calls[0]?.[1]?.signal?.aborted).toBe(true);
  });

  it('keeps response body consumption under the same deadline', async () => {
    vi.useFakeTimers();
    const fetchMock = vi.fn().mockImplementation((_url: string, init?: RequestInit) => ({
      ok: true,
      json: () =>
        new Promise((_resolve, reject) => {
          const signal = init?.signal;
          signal?.addEventListener('abort', () => reject(signal.reason), { once: true });
        }),
    }));
    vi.stubGlobal('fetch', fetchMock);

    const pending = loadRuntimeSiteConfig();
    const rejection = expect(pending).rejects.toThrow('timed out after 3000 ms');
    await vi.advanceTimersByTimeAsync(3_000);
    await rejection;

    expect(fetchMock.mock.calls[0]?.[1]?.signal?.aborted).toBe(true);
  });

  describe('the copy shared across requests', () => {
    function serving(document: object) {
      return vi.fn().mockResolvedValue({ ok: true, json: async () => document });
    }

    it('answers every render for 30 seconds, then asks the gateway again', async () => {
      vi.useFakeTimers();
      const fetchMock = serving(runtimeDocument);
      vi.stubGlobal('fetch', fetchMock);

      await loadRuntimeSiteConfig();
      await vi.advanceTimersByTimeAsync(29_000);
      await loadRuntimeSiteConfig();
      expect(fetchMock).toHaveBeenCalledTimes(1);

      await vi.advanceTimersByTimeAsync(1_000);
      await loadRuntimeSiteConfig();
      expect(fetchMock).toHaveBeenCalledTimes(2);
    });

    it('asks the gateway once for renders that arrive together', async () => {
      const fetchMock = serving(runtimeDocument);
      vi.stubGlobal('fetch', fetchMock);

      const results = await Promise.all([1, 2, 3].map(() => loadRuntimeSiteConfig()));

      expect(fetchMock).toHaveBeenCalledTimes(1);
      expect(new Set(results).size).toBe(1);
    });

    it('serves the last good document while the gateway fails, and retries shortly', async () => {
      vi.useFakeTimers();
      const fetchMock = serving(runtimeDocument);
      vi.stubGlobal('fetch', fetchMock);
      const good = await loadRuntimeSiteConfig();

      fetchMock.mockReset().mockRejectedValue(new Error('offline'));
      await vi.advanceTimersByTimeAsync(30_000);

      await expect(loadRuntimeSiteConfig()).resolves.toBe(good);
      expect(fetchMock).toHaveBeenCalledTimes(1);
      expect(console.error).toHaveBeenCalled();

      // Not on every render while it stays down...
      await loadRuntimeSiteConfig();
      expect(fetchMock).toHaveBeenCalledTimes(1);

      // ...but again a few seconds later, and a recovered gateway is used.
      fetchMock.mockReset().mockResolvedValue({
        ok: true,
        json: async () => ({
          ...runtimeDocument,
          distribution: { id: 'next', display_name: '', release: '2' },
        }),
      });
      await vi.advanceTimersByTimeAsync(5_000);
      await expect(loadRuntimeSiteConfig()).resolves.toMatchObject({
        distribution: { id: 'next' },
      });
    });

    // Setup ends with a full page load that has to see setup.required turn
    // false, or SetupGate sends the new admin straight back to /setup.
    it('reads a deployment that is mid-setup, or missing a setting, fresh every time', async () => {
      for (const flags of [
        { setup: { required: true } },
        { configuration: { incomplete: true } },
      ]) {
        forgetRuntimeSiteConfig();
        const fetchMock = serving({ ...runtimeDocument, ...flags });
        vi.stubGlobal('fetch', fetchMock);

        await loadRuntimeSiteConfig();
        await loadRuntimeSiteConfig();

        expect(fetchMock, JSON.stringify(flags)).toHaveBeenCalledTimes(2);
      }
    });
  });
});
