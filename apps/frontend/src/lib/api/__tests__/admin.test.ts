import { describe, expect, it, vi, afterEach, beforeEach } from 'vitest';
import {
  applyRoleQuota,
  clearOffloadRoute,
  clearRouteWeight,
  createProviderRouteModel,
  createProviderRouteCandidate,
  resetProviderRouteCapabilities,
  updateProviderRouteCapabilities,
  deleteProviderRoute,
  deleteProviderRouteCandidate,
  removeProviderRoute,
  getGeoAnalytics,
  getRoutewiseDecisions,
  listProviderKeyProviders,
  listOpenRouterProviderOptions,
  listProviderRoutes,
  listRouteWeights,
  listRoutewiseProbeSamples,
  listRoutewiseSettings,
  updateUser,
  unlinkUserSsoIdentity,
  getUserDetail,
  listModelVisibility,
  listOffloadRoutes,
  previewRoleQuotaApply,
  resetRoutewiseSetting,
  runRoutewiseProbe,
  setOffloadRoute,
  setRouteWeight,
  updateProviderRoute,
  updateProviderRouteStrategy,
  updateRoutewiseSetting,
  updateRuntimeSetting,
  verifyProviderRoute,
  verifyProviderRouteModel,
  verifyProviderRouteCandidate,
  updateModelVisibility,
  listBatchModelLimits,
  updateBatchModelLimit,
  listAdminOrganizations,
  listRecentRequests,
  listUsers,
  deleteExperiment,
  getExperiment,
  getExperimentPair,
  getExperimentSummary,
  listExperimentPairs,
  listExperiments,
  saveExperiment,
  stopExperiment,
  surfacesServedBy,
  updateExperimentSettings,
} from '../admin';
import type { RuntimeModelCapabilities, SaveExperimentPayload } from '../admin';
import { setAccessToken } from '../client';

const ROUTE_CAPABILITIES: RuntimeModelCapabilities = {
  context_length: 32768,
  max_output_length: 8192,
  input_modalities: ['text'],
  supports_tools: false,
};

const fetchMock = vi.fn();

// Build a JWT-shaped token that won't expire during this test run (1h is more
// than enough — vitest aborts long before that).
function makeFakeToken(): string {
  const header = btoa(JSON.stringify({ alg: 'HS256', typ: 'JWT' }));
  const payload = btoa(JSON.stringify({ exp: Math.floor(Date.now() / 1000) + 3600 }));
  return `${header}.${payload}.sig`;
}

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal('fetch', fetchMock);
  // client.ts reads sessionStorage for the access token; stub it for the test environment
  vi.stubGlobal('sessionStorage', {
    getItem: () => null,
    setItem: () => undefined,
    removeItem: () => undefined,
  });
  // Provide a non-expired token so fetchWithAuth skips token refresh
  setAccessToken(makeFakeToken());
});

afterEach(() => {
  setAccessToken(null);
  vi.unstubAllGlobals();
});

describe('the organization of an account, in the Users tab', () => {
  const ok = (body: unknown) =>
    new Response(JSON.stringify(body), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    });

  it('asks for the members of one organization, or for the accounts that have none', async () => {
    // A new answer for each call: the body of one can be read once.
    fetchMock.mockImplementation(async () => ok({ total: 0, users: [] }));

    await listUsers({ organizationId: 'o-1' });
    await listUsers({ organizationId: 'none' });
    await listUsers({});

    const query = (call: number) =>
      new URL(String(fetchMock.mock.calls[call][0]), 'http://console.test').searchParams;
    expect(query(0).get('organization_id')).toBe('o-1');
    expect(query(1).get('organization_id')).toBe('none');
    expect(query(2).has('organization_id')).toBe(false);
  });

  it('reads the organizations of the deployment for the filter', async () => {
    fetchMock.mockResolvedValueOnce(
      ok({ organizations: [{ id: 'o-1', name: 'Example University', member_count: 3 }] }),
    );

    const organizations = await listAdminOrganizations();

    // The names alone: the filter needs no member, connection or spend.
    expect(String(fetchMock.mock.calls[0][0])).toContain('/admin/organizations/names');
    expect(organizations).toEqual([{ id: 'o-1', name: 'Example University', member_count: 3 }]);
  });
});

describe('recent requests client', () => {
  const ok = (body: unknown) =>
    new Response(JSON.stringify(body), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    });

  it('asks for one account by its exact id, apart from the search', async () => {
    fetchMock.mockImplementation(async () => ok({ requests: [], total: 0, limit: 25, offset: 0 }));

    await listRecentRequests(
      25,
      0,
      undefined,
      undefined,
      'all',
      undefined,
      undefined,
      undefined,
      false,
      {},
      null,
      'user-1',
    );
    await listRecentRequests(25, 0, 'ada');

    const query = (call: number) =>
      new URL(String(fetchMock.mock.calls[call][0]), 'http://console.test').searchParams;
    expect(query(0).get('account_id')).toBe('user-1');
    expect(query(0).has('user_id')).toBe(false);
    expect(query(1).get('user_id')).toBe('ada');
    expect(query(1).has('account_id')).toBe(false);
  });
});

describe('role quota client', () => {
  it('previewRoleQuotaApply hits GET preview endpoint', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({ role: 'pro', quota: 250, keys_affected: 5, users_affected: 4 }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      ),
    );
    const out = await previewRoleQuotaApply('pro');
    expect(out).toEqual({ role: 'pro', quota: 250, keys_affected: 5, users_affected: 4 });
    const [url] = fetchMock.mock.calls[0];
    expect(String(url)).toContain('/admin/quota/role-apply-preview?role=pro');
  });

  it('applyRoleQuota POSTs with role body', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ role: 'pro', quota: 250, keys_updated: 5 }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    );
    const out = await applyRoleQuota('pro');
    expect(out).toEqual({ role: 'pro', quota: 250, keys_updated: 5 });
    const [, init] = fetchMock.mock.calls[0];
    expect(init.method).toBe('POST');
    expect(JSON.parse(init.body as string)).toEqual({ role: 'pro' });
  });

  it('applyRoleQuota sends the currency of a native amount', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({ role: 'pro', currency: 'CNY', quota: 15, amount: 100, keys_updated: 5 }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      ),
    );
    await applyRoleQuota('pro', 'CNY');
    const [, init] = fetchMock.mock.calls[0];
    expect(JSON.parse(init.body as string)).toEqual({ role: 'pro', currency: 'CNY' });
  });
});

describe('runtime setting client', () => {
  it('updateRuntimeSetting sends only the value unless a currency is given', async () => {
    const answer = () =>
      new Response(JSON.stringify({ key: 'user_daily_quota_pro', value: 15 }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    fetchMock.mockResolvedValueOnce(answer()).mockResolvedValueOnce(answer());

    await updateRuntimeSetting('max_concurrent_requests_per_user', 5);
    await updateRuntimeSetting('user_daily_quota_pro', 120, undefined, 'CNY');

    const [firstUrl, first] = fetchMock.mock.calls[0];
    expect(String(firstUrl)).toContain('/admin/settings/max_concurrent_requests_per_user');
    expect(first.method).toBe('PATCH');
    expect(JSON.parse(first.body as string)).toEqual({ value: 5 });
    const [, second] = fetchMock.mock.calls[1];
    expect(JSON.parse(second.body as string)).toEqual({ value: 120, currency: 'CNY' });
  });
});

describe('geo analytics client', () => {
  const validResponse = () => ({
    meta: {
      source: 'api_logs',
      generated_at: '2026-07-16T00:00:00Z',
      start: '2026-07-15T23:00:00Z',
      hours: 1,
      rows_total: 3,
      rows_with_ip: 3,
      geoip: { country: true, provider: 'dbip-lite', attribution: null },
      degraded: false,
      degraded_reasons: [],
      unmapped_alpha2: [],
      notes: [],
    },
    bucket_cols: ['c', 'cont', 'n', 'tout'],
    hours_index: ['2026-07-15T23:00:00Z'],
    hours: [{ b: [['USA', 'NA', 3, 120]] }],
  });

  it('requests an authenticated allowed window and forwards cancellation', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify(validResponse()), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    );
    const controller = new AbortController();

    await getGeoAnalytics({
      days: 30,
      signal: controller.signal,
    });

    const [url, init] = fetchMock.mock.calls[0];
    const parsed = new URL(String(url));
    expect(parsed.pathname).toBe('/admin/analytics/geo');
    expect(Object.fromEntries(parsed.searchParams)).toEqual({ days: '30' });
    expect(init.signal).toBe(controller.signal);
    expect((init.headers as Headers).get('Authorization')).toMatch(/^Bearer /);
  });

  it('accepts only the exact compact demand bucket contract', async () => {
    const response = validResponse();
    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify(response), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    );

    await expect(getGeoAnalytics()).resolves.toEqual(response);
  });

  it('rejects a legacy or reordered bucket contract', async () => {
    const response = validResponse();
    response.bucket_cols = ['c', 'n', 'cont', 'tout'];
    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify(response), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    );

    await expect(getGeoAnalytics()).rejects.toThrow('invalid bucket column contract');
  });

  it('rejects malformed compact bucket rows at the API boundary', async () => {
    const response = validResponse();
    response.hours = [{ b: [['USA', 'NA', 3, 120, 4]] }];
    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify(response), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    );

    await expect(getGeoAnalytics()).rejects.toThrow('invalid structure');
  });
});

describe('provider key client', () => {
  it('listProviderKeyProviders hits provider-key provider list endpoint', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ providers: ['featherless', 'zai'] }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    );

    const out = await listProviderKeyProviders();

    expect(out.providers).toEqual(['featherless', 'zai']);
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toContain('/admin/provider-keys/providers');
    expect(init.headers).toBeInstanceOf(Headers);
    expect((init.headers as Headers).get('Authorization')).toMatch(/^Bearer /);
  });
});

describe('model visibility client', () => {
  it('listModelVisibility hits model visibility endpoint', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          models: [
            {
              model_id: 'gpt-4o-mini',
              baseline_required_role: 'free',
              override_required_role: null,
              effective_required_role: 'free',
            },
          ],
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      ),
    );

    const out = await listModelVisibility();

    expect(out.models[0]).toMatchObject({
      model_id: 'gpt-4o-mini',
      baseline_required_role: 'free',
      override_required_role: null,
      effective_required_role: 'free',
    });
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toContain('/admin/models/visibility');
    expect(init.headers).toBeInstanceOf(Headers);
    expect((init.headers as Headers).get('Authorization')).toMatch(/^Bearer /);
  });

  it('updateModelVisibility PATCHes the model visibility endpoint', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          model_id: 'gpt-4o-mini',
          baseline_required_role: 'free',
          override_required_role: 'internal',
          effective_required_role: 'internal',
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      ),
    );

    const out = await updateModelVisibility('gpt-4o-mini', 'internal');

    expect(out.override_required_role).toBe('internal');
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toContain('/admin/models/gpt-4o-mini/visibility');
    expect(init.method).toBe('PATCH');
    expect(init.headers).toBeInstanceOf(Headers);
    expect((init.headers as Headers).get('Content-Type')).toBe('application/json');
    expect((init.headers as Headers).get('Authorization')).toMatch(/^Bearer /);
    expect(JSON.parse(init.body as string)).toEqual({ required_role: 'internal' });
  });

  it('updateModelVisibility sends null required_role when clearing visibility role', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          model_id: 'gpt-4o-mini',
          baseline_required_role: 'free',
          override_required_role: null,
          effective_required_role: 'free',
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      ),
    );

    const out = await updateModelVisibility('gpt-4o-mini', null);

    expect(out.override_required_role).toBeNull();
    const [, init] = fetchMock.mock.calls[0];
    expect(init.method).toBe('PATCH');
    expect(JSON.parse(init.body as string)).toEqual({ required_role: null });
  });
});

describe('batch concurrency client', () => {
  const limit = {
    model_id: 'org/glm-4.7',
    max_concurrency: 3,
    effective_concurrency: 3,
    running: 1,
    queued: 12,
  };

  it('listBatchModelLimits GETs every model cap with the default', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ default_concurrency: 4, models: [limit] }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    );

    const out = await listBatchModelLimits();

    expect(out.default_concurrency).toBe(4);
    expect(out.models[0]).toEqual(limit);
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toContain('/admin/batch/models');
    expect((init.headers as Headers).get('Authorization')).toMatch(/^Bearer /);
  });

  it('updateBatchModelLimit PATCHes the cap to the encoded model path', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify(limit), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    );

    const out = await updateBatchModelLimit('org/glm-4.7', 3);

    expect(out.effective_concurrency).toBe(3);
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toContain('/admin/batch/models/org%2Fglm-4.7');
    expect(init.method).toBe('PATCH');
    expect((init.headers as Headers).get('Content-Type')).toBe('application/json');
    expect(JSON.parse(init.body as string)).toEqual({ max_concurrency: 3 });
  });

  it('updateBatchModelLimit sends null to clear the cap', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ ...limit, max_concurrency: null, effective_concurrency: 4 }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    );

    const out = await updateBatchModelLimit('org/glm-4.7', null);

    expect(out.max_concurrency).toBeNull();
    const [, init] = fetchMock.mock.calls[0];
    expect(JSON.parse(init.body as string)).toEqual({ max_concurrency: null });
  });
});

describe('admin user client', () => {
  it('updateUser PATCHes disabled_models in the request body', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({ user_id: 'user-1', updated_fields: ['disabled_models'], message: 'ok' }),
        {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        },
      ),
    );

    const out = await updateUser('user-1', {
      disabled_models: ['claude-3-5-sonnet', 'gpt-4o-mini'],
    });

    expect(out.updated_fields).toEqual(['disabled_models']);
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toContain('/admin/users/user-1');
    expect(init.method).toBe('PATCH');
    expect((init.headers as Headers).get('Content-Type')).toBe('application/json');
    expect(JSON.parse(init.body as string)).toEqual({
      disabled_models: ['claude-3-5-sonnet', 'gpt-4o-mini'],
    });
  });

  it('getUserDetail carries the account’s single sign-on identities', async () => {
    const identity = {
      id: 'idn_1',
      provider_id: 'example-univ',
      provider_name: 'Example University',
      email: 'carol@example.edu',
      linked_at: '2026-11-01T12:00:00Z',
      last_login_at: null,
    };
    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ id: 'user-1', sso_identities: [identity] }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    );

    const out = await getUserDetail('user-1');

    expect(out.sso_identities).toEqual([identity]);
    expect(String(fetchMock.mock.calls[0][0])).toMatch(/\/admin\/users\/user-1\/detail$/);
  });

  it('unlinkUserSsoIdentity POSTs the administrator’s password for one identity', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ message: 'Single sign-on identity unlinked.' }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    );

    const out = await unlinkUserSsoIdentity('user/1', 'idn 1', 'Admin-pw-1');

    expect(out).toEqual({ message: 'Single sign-on identity unlinked.' });
    const [url, init] = fetchMock.mock.calls[0];
    // Each id is one path segment, whatever it contains.
    expect(String(url)).toMatch(/\/admin\/users\/user%2F1\/sso-identities\/idn%201\/unlink$/);
    expect(init.method).toBe('POST');
    expect((init.headers as Headers).get('Authorization')).toMatch(/^Bearer /);
    expect(JSON.parse(init.body as string)).toEqual({ password: 'Admin-pw-1' });
  });

  it('unlinkUserSsoIdentity sends no password for an administrator who confirms by code', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ message: 'Single sign-on identity unlinked.' }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    );

    await unlinkUserSsoIdentity('user-1', 'idn_1');

    expect(JSON.parse(fetchMock.mock.calls[0][1].body as string)).toEqual({});
  });

  it('unlinkUserSsoIdentity keeps the gateway’s reason for a refusal', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({ error: { message: 'Current password is incorrect.', code: 400 } }),
        { status: 400, headers: { 'Content-Type': 'application/json' } },
      ),
    );

    await expect(unlinkUserSsoIdentity('user-1', 'idn_1', 'wrong')).rejects.toMatchObject({
      message: 'Current password is incorrect.',
      statusCode: 400,
    });
  });
});

describe('route weight client', () => {
  it('listRouteWeights hits the route weight endpoint', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          routes: [
            {
              model_id: 'gpt-4o-mini',
              strategy: 'routewise',
              endpoint_id: 'gpt-4o-mini:local',
              provider: 'local',
              base_url: 'http://localhost:8000',
              yaml_weight: 1,
              override_weight: null,
              effective_weight: 1,
            },
          ],
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      ),
    );

    const out = await listRouteWeights();

    expect(out[0]).toMatchObject({
      endpoint_id: 'gpt-4o-mini:local',
      strategy: 'routewise',
      effective_weight: 1,
    });
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toMatch(/\/admin\/routing\/weights$/);
    expect(init.headers).toBeInstanceOf(Headers);
    expect((init.headers as Headers).get('Authorization')).toMatch(/^Bearer /);
  });

  it('setRouteWeight PUTs weight body to endpoint route', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          model_id: 'gpt-4o-mini',
          strategy: 'routewise',
          endpoint_id: 'gpt-4o-mini:remote',
          provider: 'remote',
          base_url: 'https://api.example.test',
          yaml_weight: 2,
          override_weight: 4,
          effective_weight: 4,
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      ),
    );

    const out = await setRouteWeight('gpt-4o-mini', 'gpt-4o-mini:remote', 4);

    expect(out.override_weight).toBe(4);
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toContain('/admin/routing/weights/gpt-4o-mini/gpt-4o-mini%3Aremote');
    expect(init.method).toBe('PUT');
    expect((init.headers as Headers).get('Content-Type')).toBe('application/json');
    expect(JSON.parse(init.body as string)).toEqual({ weight: 4 });
  });

  it('clearRouteWeight DELETEs endpoint route override', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          model_id: 'gpt-4o-mini',
          strategy: 'routewise',
          endpoint_id: 'gpt-4o-mini:remote',
          provider: 'remote',
          base_url: 'https://api.example.test',
          yaml_weight: 2,
          override_weight: null,
          effective_weight: 2,
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      ),
    );

    const out = await clearRouteWeight('gpt-4o-mini', 'gpt-4o-mini:remote');

    expect(out.override_weight).toBeNull();
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toContain('/admin/routing/weights/gpt-4o-mini/gpt-4o-mini%3Aremote');
    expect(init.method).toBe('DELETE');
  });
});

describe('offload route client', () => {
  const offload = {
    model_id: 'org/glm-4.7',
    route_id: 'org/glm-4.7:reserved-api',
    wait_seconds: 5,
    endpoint_id: 'org/glm-4.7:reserved-api',
    active: true,
    inactive_reason: null,
    updated_at: null,
    updated_by: 'admin@example.com',
  };

  it('listOffloadRoutes GETs every stored offload route', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({ queue_enabled: true, max_wait_seconds: 30, offload_routes: [offload] }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      ),
    );

    const out = await listOffloadRoutes();

    expect(out.max_wait_seconds).toBe(30);
    expect(out.offload_routes[0].route_id).toBe('org/glm-4.7:reserved-api');
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toContain('/admin/routing/offload-routes');
    expect((init.headers as Headers).get('Authorization')).toMatch(/^Bearer /);
  });

  it('setOffloadRoute PUTs the route and wait to the encoded model path', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ model_id: 'org/glm-4.7', offload }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    );

    const out = await setOffloadRoute('org/glm-4.7', 'org/glm-4.7:reserved-api', 5);

    expect(out.offload?.active).toBe(true);
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toContain('/admin/routing/offload-routes/org%2Fglm-4.7');
    expect(init.method).toBe('PUT');
    expect((init.headers as Headers).get('Content-Type')).toBe('application/json');
    // The policy is replaced whole, so a caller that sets no limit clears it.
    expect(JSON.parse(init.body as string)).toEqual({
      route_id: 'org/glm-4.7:reserved-api',
      wait_seconds: 5,
      engine_queue_limit: null,
      max_input_tokens: null,
    });
  });

  it('setOffloadRoute sends the limits with the route', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ model_id: 'org/glm-4.7', offload }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    );

    await setOffloadRoute('org/glm-4.7', 'org/glm-4.7:reserved-api', 5, {
      engineQueueLimit: 3,
      maxInputTokens: 32000,
    });

    const [, init] = fetchMock.mock.calls[0];
    expect(JSON.parse(init.body as string)).toEqual({
      route_id: 'org/glm-4.7:reserved-api',
      wait_seconds: 5,
      engine_queue_limit: 3,
      max_input_tokens: 32000,
    });
  });

  it('clearOffloadRoute DELETEs the model offload route', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ model_id: 'org/glm-4.7', offload: null }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    );

    const out = await clearOffloadRoute('org/glm-4.7');

    expect(out.offload).toBeNull();
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toContain('/admin/routing/offload-routes/org%2Fglm-4.7');
    expect(init.method).toBe('DELETE');
  });
});

describe('experiment surfaces', () => {
  it('serves every API to a route target, and every API but Messages to a router target', () => {
    expect(surfacesServedBy('route')).toEqual(['chat', 'completions', 'messages', 'responses']);
    expect(surfacesServedBy('router')).toEqual(['chat', 'completions', 'responses']);
  });
});

describe('experiments client', () => {
  const ok = (body: unknown) =>
    new Response(JSON.stringify(body), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    });
  const payload: SaveExperimentPayload = {
    expected_version: 3,
    name: 'Candidate engine',
    notes: '',
    source_model: 'org/chat-a',
    variant: {
      kind: 'engine',
      target: { mode: 'route', model: 'org/chat-a', route_id: 'org/chat-a:candidate' },
    },
    rate: 0.1,
    sample_by: 'conversation',
    salt: null,
    filters: {
      include_roles: [],
      exclude_roles: ['admin'],
      exclude_users: [],
      exclude_projects: [],
      exclude_organizations: [],
      research_consent_only: false,
      stream: 'any',
      source: 'interactive',
      max_prompt_chars: null,
      surfaces: ['chat', 'responses'],
    },
    caps: { max_in_flight: 4, daily_budget_usd: 10, daily_requests: null, timeout_s: 300 },
    priority: 'lowest',
    store_text: false,
    state: 'running',
    expires_at: null,
    allow_shared_capacity: false,
  };

  it('lists the experiments from their own admin path', async () => {
    fetchMock.mockResolvedValueOnce(
      ok({ settings: {}, snapshot_fresh: true, experiments: [], unreadable: [], limits: {} }),
    );

    const out = await listExperiments();

    expect(out.snapshot_fresh).toBe(true);
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toMatch(/\/admin\/experiments$/);
    expect((init.headers as Headers).get('Authorization')).toMatch(/^Bearer /);
  });

  it('reads one experiment by its escaped id', async () => {
    fetchMock.mockResolvedValueOnce(ok({ experiment_id: 'cand/1' }));

    await getExperiment('cand/1');

    expect(String(fetchMock.mock.calls[0][0])).toMatch(/\/admin\/experiments\/cand%2F1$/);
  });

  it('sends a save without a password until the gateway asks for one', async () => {
    fetchMock.mockImplementation(async () => ok({ experiment_id: 'cand-1' }));

    await saveExperiment('cand/1', payload);
    await saveExperiment('cand/1', payload, 'hunter2');
    // An empty password: a code or a fresh single sign-on confirms instead.
    await saveExperiment('cand/1', payload, '');

    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toContain('/admin/experiments/cand%2F1');
    expect(init.method).toBe('PUT');
    expect(JSON.parse(init.body as string)).toEqual(payload);
    expect(JSON.parse(fetchMock.mock.calls[1][1].body as string)).toEqual({
      ...payload,
      password: 'hunter2',
    });
    expect(JSON.parse(fetchMock.mock.calls[2][1].body as string)).toEqual({
      ...payload,
      password: '',
    });
  });

  it('patches only the settings it changes', async () => {
    fetchMock.mockImplementation(async () =>
      ok({ enabled: false, max_in_flight: 8, retention_days: 30 }),
    );

    await updateExperimentSettings({ enabled: false });
    await updateExperimentSettings({ enabled: true, max_in_flight: 16 }, 'pw');

    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toMatch(/\/admin\/experiments\/settings$/);
    expect(init.method).toBe('PATCH');
    expect(JSON.parse(init.body as string)).toEqual({ enabled: false });
    expect(JSON.parse(fetchMock.mock.calls[1][1].body as string)).toEqual({
      enabled: true,
      max_in_flight: 16,
      password: 'pw',
    });
  });

  it('stops with a POST and deletes with a DELETE', async () => {
    fetchMock.mockImplementation(async () => ok({ experiment_id: 'cand-1' }));

    await stopExperiment('cand-1');
    await deleteExperiment('cand-1');

    expect(String(fetchMock.mock.calls[0][0])).toMatch(/\/experiments\/cand-1\/stop$/);
    expect(fetchMock.mock.calls[0][1].method).toBe('POST');
    expect(String(fetchMock.mock.calls[1][0])).toMatch(/\/experiments\/cand-1$/);
    expect(fetchMock.mock.calls[1][1].method).toBe('DELETE');
  });

  it('asks for a summary window and version, and skips the cache only on refresh', async () => {
    fetchMock.mockImplementation(async () => ok({ experiment_id: 'cand-1' }));

    await getExperimentSummary('cand-1');
    await getExperimentSummary('cand-1', { hours: 168, version: 4, refresh: true });

    const query = (call: number) =>
      new URL(String(fetchMock.mock.calls[call][0]), 'http://console.test').searchParams;
    expect(String(fetchMock.mock.calls[0][0])).toContain('/experiments/cand-1/summary?');
    expect(query(0).get('hours')).toBe('24');
    expect(query(0).has('version')).toBe(false);
    expect(query(0).has('refresh')).toBe(false);
    expect(query(1).get('hours')).toBe('168');
    expect(query(1).get('version')).toBe('4');
    expect(query(1).get('refresh')).toBe('true');
  });

  it("pages samples by outcome, version and cursor, and reads one by its shadow's id", async () => {
    fetchMock.mockImplementation(async () => ok({ experiment_id: 'cand-1', samples: [] }));

    await listExperimentPairs('cand-1');
    await listExperimentPairs('cand-1', {
      outcome: 'shadow_failed',
      limit: 50,
      cursor: 'abc_-',
      hours: 6,
      version: 2,
    });
    await getExperimentPair('cand-1', 'shd 1&2');

    const url = (call: number) => new URL(String(fetchMock.mock.calls[call][0]), 'http://c.test');
    expect(url(0).pathname).toMatch(/\/experiments\/cand-1\/pairs$/);
    expect(Object.fromEntries(url(0).searchParams)).toEqual({ outcome: 'all' });
    expect(Object.fromEntries(url(1).searchParams)).toEqual({
      outcome: 'shadow_failed',
      limit: '50',
      cursor: 'abc_-',
      hours: '6',
      version: '2',
    });
    expect(url(2).pathname).toMatch(/\/experiments\/cand-1\/pair$/);
    expect(url(2).searchParams.get('shadow_request_id')).toBe('shd 1&2');
  });
});

describe('provider route client', () => {
  it('listProviderRoutes hits the provider routes endpoint', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          provider_options: [
            {
              provider: 'openrouter',
              label: 'OpenRouter',
              kind: 'openrouter',
              key_provider: 'openrouter',
              default_base_url: 'https://openrouter.ai/api/v1',
            },
          ],
          openrouter_provider_options: [{ provider: 'parasail', label: 'Parasail' }],
          routes: [
            {
              model_id: 'minimax-fast',
              strategy: 'routewise',
              route_id: 'minimax-fast:featherless-api',
              route_type: 'concurrency',
              provider: 'featherless',
              upstream_provider: 'featherless',
              key_provider: 'featherless',
              base_url: 'https://api.featherless.ai/v1',
              api_key_id: null,
              api_key: {
                id: null,
                provider: 'featherless',
                label: 'Provider default',
                key_prefix: null,
                source: 'default',
              },
              provider_model_id: 'MiniMaxAI/MiniMax-M2.5',
              quota_limit: null,
              endpoint_id: 'minimax-fast:featherless-api',
              quota_current_limit: null,
              quota_used: null,
              quota_remaining: null,
              quota_reset_at: null,
              yaml_weight: 1,
              effective_weight: 1,
              source: 'yaml',
              updated_at: null,
              updated_by: null,
            },
          ],
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      ),
    );

    const out = await listProviderRoutes();

    expect(out.routes[0].route_id).toBe('minimax-fast:featherless-api');
    expect(out.routes[0].quota_remaining).toBeNull();
    expect(out.provider_options[0].provider).toBe('openrouter');
    expect(out.openrouter_provider_options?.[0].provider).toBe('parasail');
    const [url] = fetchMock.mock.calls[0];
    expect(String(url)).toMatch(/\/admin\/routing\/provider-routes$/);
  });

  it('listOpenRouterProviderOptions hits model endpoint discovery', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          provider_model_id: 'minimax/minimax-m2.5',
          providers: [
            { provider: 'inceptron', label: 'Inceptron' },
            { provider: 'chutes', label: 'Chutes' },
          ],
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      ),
    );

    const out = await listOpenRouterProviderOptions('minimax/minimax-m2.5');

    expect(out.providers.map((provider) => provider.provider)).toEqual(['inceptron', 'chutes']);
    const [url] = fetchMock.mock.calls[0];
    expect(String(url)).toContain(
      '/admin/routing/openrouter-providers?provider_model_id=minimax%2Fminimax-m2.5',
    );
  });

  it('updateProviderRoute PUTs provider target body', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          model_id: 'minimax-fast',
          strategy: 'routewise',
          route_id: 'minimax-fast:featherless-api',
          route_type: 'concurrency',
          provider: 'featherless',
          upstream_provider: 'openrouter',
          openrouter_provider: 'parasail',
          openrouter_sort: null,
          key_provider: 'openrouter',
          base_url: 'https://openrouter.ai/api/v1',
          api_key_id: 'key-1',
          api_key: {
            id: 'key-1',
            provider: 'openrouter',
            label: 'staging',
            key_prefix: 'sk-or...1234',
            source: 'db',
          },
          provider_model_id: 'minimax/minimax-m2.5',
          quota_limit: null,
          concurrency_limit: 3,
          endpoint_id: 'minimax-fast:openrouter[parasail]-api',
          yaml_weight: 1,
          effective_weight: 1,
          source: 'override',
          updated_at: null,
          updated_by: '127.0.0.1',
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      ),
    );

    const out = await updateProviderRoute('minimax-fast', 'minimax-fast:featherless-api', {
      upstream_provider: 'openrouter',
      openrouter_provider: 'parasail',
      base_url: 'https://openrouter.ai/api/v1',
      api_key_id: 'key-1',
      provider_model_id: 'minimax/minimax-m2.5',
      quota_limit: 8000,
      concurrency_limit: 3,
    });

    expect(out.provider).toBe('featherless');
    expect(out.upstream_provider).toBe('openrouter');
    expect(out.openrouter_provider).toBe('parasail');
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toContain(
      '/admin/routing/provider-routes/minimax-fast/minimax-fast%3Afeatherless-api',
    );
    expect(init.method).toBe('PUT');
    expect(JSON.parse(init.body as string)).toEqual({
      upstream_provider: 'openrouter',
      openrouter_provider: 'parasail',
      openrouter_sort: null,
      base_url: 'https://openrouter.ai/api/v1',
      api_key_id: 'key-1',
      provider_model_id: 'minimax/minimax-m2.5',
      quota_limit: 8000,
      concurrency_limit: 3,
    });
  });

  it('updateProviderRoute sends a capability change in the same body', async () => {
    const ok = () =>
      new Response(JSON.stringify({ route_id: 'minimax-fast:featherless-api' }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    fetchMock.mockResolvedValueOnce(ok()).mockResolvedValueOnce(ok());
    const target = {
      upstream_provider: 'featherless',
      base_url: 'https://api.featherless.ai/v1',
    };
    const capabilities: RuntimeModelCapabilities = {
      context_length: 32768,
      max_output_length: 8192,
      input_modalities: ['text'],
      supports_tools: false,
    };

    await updateProviderRoute('minimax-fast', 'minimax-fast:featherless-api', {
      ...target,
      capabilities,
    });
    await updateProviderRoute('minimax-fast', 'minimax-fast:featherless-api', {
      ...target,
      reset_capabilities: true,
    });

    const set = JSON.parse(fetchMock.mock.calls[0][1].body as string);
    expect(set.capabilities).toEqual(capabilities);
    expect(set).not.toHaveProperty('reset_capabilities');
    const reset = JSON.parse(fetchMock.mock.calls[1][1].body as string);
    expect(reset.reset_capabilities).toBe(true);
    expect(reset).not.toHaveProperty('capabilities');
  });

  it('verifyProviderRoute POSTs provider target body to dry-run endpoint', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    );

    const out = await verifyProviderRoute('minimax-fast', 'minimax-fast:featherless-api', {
      upstream_provider: 'openrouter',
      openrouter_provider: 'parasail',
      base_url: 'https://openrouter.ai/api/v1',
      deployment_type: 'provider_api',
      api_key_id: 'key-1',
      provider_model_id: 'minimax/minimax-m2.5',
      quota_limit: 8000,
      concurrency_limit: 3,
    });

    expect(out.ok).toBe(true);
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toContain(
      '/admin/routing/provider-route-verifications/minimax-fast/minimax-fast%3Afeatherless-api',
    );
    expect(init.method).toBe('POST');
    expect(JSON.parse(init.body as string)).toEqual({
      upstream_provider: 'openrouter',
      openrouter_provider: 'parasail',
      openrouter_sort: null,
      base_url: 'https://openrouter.ai/api/v1',
      deployment_type: 'provider_api',
      api_key_id: 'key-1',
      provider_model_id: 'minimax/minimax-m2.5',
      quota_limit: 8000,
      concurrency_limit: 3,
    });
  });

  it('deleteProviderRoute DELETEs provider route override', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          model_id: 'minimax-fast',
          strategy: 'routewise',
          route_id: 'minimax-fast:featherless-api',
          route_type: 'concurrency',
          provider: 'featherless',
          upstream_provider: 'featherless',
          key_provider: 'featherless',
          base_url: 'https://api.featherless.ai/v1',
          api_key_id: null,
          api_key: {
            id: null,
            provider: 'featherless',
            label: 'Provider default',
            key_prefix: null,
            source: 'default',
          },
          provider_model_id: 'MiniMaxAI/MiniMax-M2.5',
          quota_limit: null,
          endpoint_id: 'minimax-fast:featherless-api',
          yaml_weight: 1,
          effective_weight: 1,
          source: 'yaml',
          updated_at: null,
          updated_by: null,
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      ),
    );

    const out = await deleteProviderRoute('minimax-fast', 'minimax-fast:featherless-api');

    expect(out.source).toBe('yaml');
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toContain(
      '/admin/routing/provider-routes/minimax-fast/minimax-fast%3Afeatherless-api',
    );
    expect(init.method).toBe('DELETE');
  });

  it('createProviderRouteCandidate POSTs runtime provider route payload', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          model_id: 'minimax-fast',
          strategy: 'routewise',
          route_id: 'minimax-fast:openrouter[parasail]-api',
          route_type: 'on_demand',
          provider: 'openrouter',
          upstream_provider: 'openrouter',
          openrouter_provider: 'parasail',
          openrouter_sort: null,
          key_provider: 'openrouter',
          base_url: 'https://openrouter.ai/api/v1',
          api_key_id: 'key-1',
          api_key: {
            id: 'key-1',
            provider: 'openrouter',
            label: 'staging',
            key_prefix: 'sk-or...1234',
            source: 'db',
          },
          provider_model_id: 'minimax/minimax-m2.5',
          quota_limit: null,
          endpoint_id: 'minimax-fast:openrouter[parasail]-api',
          yaml_weight: 1,
          effective_weight: 1,
          source: 'runtime',
          updated_at: null,
          updated_by: null,
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      ),
    );

    const out = await createProviderRouteCandidate('minimax-fast', {
      route_type: 'on_demand',
      upstream_provider: 'openrouter',
      openrouter_provider: 'parasail',
      openrouter_sort: null,
      base_url: 'https://openrouter.ai/api/v1',
      api_key_id: 'key-1',
      provider_model_id: 'minimax/minimax-m2.5',
      quota_limit: null,
      concurrency_limit: null,
      weight: 1,
      capabilities: ROUTE_CAPABILITIES,
    });

    expect(out.source).toBe('runtime');
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toContain('/admin/routing/provider-route-candidates/minimax-fast');
    expect(init.method).toBe('POST');
    expect(JSON.parse(init.body as string)).toEqual({
      route_type: 'on_demand',
      upstream_provider: 'openrouter',
      openrouter_provider: 'parasail',
      openrouter_sort: null,
      base_url: 'https://openrouter.ai/api/v1',
      api_key_id: 'key-1',
      provider_model_id: 'minimax/minimax-m2.5',
      quota_limit: null,
      concurrency_limit: null,
      weight: 1,
      capabilities: ROUTE_CAPABILITIES,
    });
  });

  it('createProviderRouteModel POSTs runtime model payload', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          model_id: 'deepseek-v4-flash',
          strategy: 'fixed',
          route_id: 'deepseek-v4-flash:openrouter-api',
          route_type: 'on_demand',
          provider: 'openrouter',
          upstream_provider: 'openrouter',
          openrouter_provider: null,
          openrouter_sort: null,
          key_provider: 'openrouter',
          base_url: 'https://openrouter.ai/api/v1',
          api_key_id: 'key-1',
          api_key: {
            id: 'key-1',
            provider: 'openrouter',
            label: 'staging',
            key_prefix: 'sk-or...1234',
            source: 'db',
          },
          provider_model_id: 'deepseek/deepseek-v4-flash',
          quota_limit: null,
          endpoint_id: 'deepseek-v4-flash:openrouter-api',
          yaml_weight: 1,
          effective_weight: 1,
          source: 'runtime',
          updated_at: null,
          updated_by: null,
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      ),
    );

    const out = await createProviderRouteModel({
      model_id: 'deepseek-v4-flash',
      strategy: 'fixed',
      required_role: 'admin',
      route_type: 'on_demand',
      upstream_provider: 'openrouter',
      openrouter_provider: null,
      openrouter_sort: null,
      base_url: 'https://openrouter.ai/api/v1',
      api_key_id: 'key-1',
      provider_model_id: 'deepseek/deepseek-v4-flash',
      quota_limit: null,
      concurrency_limit: null,
      weight: 1,
      pricing: {
        prompt: '0.14',
        completion: '0.28',
      },
      capabilities: {
        context_length: 131072,
        max_output_length: 65536,
        input_modalities: ['text', 'image'],
        supports_tools: true,
      },
    });

    expect(out.model_id).toBe('deepseek-v4-flash');
    expect(out.source).toBe('runtime');
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toContain('/admin/routing/provider-route-models');
    expect(init.method).toBe('POST');
    expect(JSON.parse(init.body as string)).toEqual({
      model_id: 'deepseek-v4-flash',
      strategy: 'fixed',
      required_role: 'admin',
      route_type: 'on_demand',
      upstream_provider: 'openrouter',
      openrouter_provider: null,
      openrouter_sort: null,
      base_url: 'https://openrouter.ai/api/v1',
      api_key_id: 'key-1',
      provider_model_id: 'deepseek/deepseek-v4-flash',
      quota_limit: null,
      concurrency_limit: null,
      weight: 1,
      pricing: {
        prompt: '0.14',
        completion: '0.28',
      },
      capabilities: {
        context_length: 131072,
        max_output_length: 65536,
        input_modalities: ['text', 'image'],
        supports_tools: true,
      },
    });
  });

  it('verifyProviderRouteModel POSTs runtime model body to dry-run endpoint', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    );

    const out = await verifyProviderRouteModel({
      model_id: 'deepseek-v4-flash',
      strategy: 'routewise',
      required_role: 'internal',
      route_type: 'on_demand',
      upstream_provider: 'openrouter',
      openrouter_provider: null,
      openrouter_sort: 'throughput',
      base_url: 'https://openrouter.ai/api/v1',
      api_key_id: null,
      provider_model_id: 'deepseek/deepseek-v4-flash',
      quota_limit: null,
      concurrency_limit: null,
      weight: 1,
      pricing: {
        prompt: '0.14',
        completion: '0.28',
      },
      capabilities: {
        context_length: 131072,
        max_output_length: 65536,
        input_modalities: ['text', 'image'],
        supports_tools: true,
      },
    });

    expect(out.ok).toBe(true);
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toContain('/admin/routing/provider-route-model-verifications');
    expect(init.method).toBe('POST');
    expect(JSON.parse(init.body as string)).toEqual({
      model_id: 'deepseek-v4-flash',
      strategy: 'routewise',
      required_role: 'internal',
      route_type: 'on_demand',
      upstream_provider: 'openrouter',
      openrouter_provider: null,
      openrouter_sort: 'throughput',
      base_url: 'https://openrouter.ai/api/v1',
      api_key_id: null,
      provider_model_id: 'deepseek/deepseek-v4-flash',
      quota_limit: null,
      concurrency_limit: null,
      weight: 1,
      pricing: {
        prompt: '0.14',
        completion: '0.28',
      },
      capabilities: {
        context_length: 131072,
        max_output_length: 65536,
        input_modalities: ['text', 'image'],
        supports_tools: true,
      },
    });
  });

  it("updateProviderRouteCapabilities PUTs one route's capabilities", async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ route_id: 'minimax-fast:openrouter[parasail]-api' }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    );

    await updateProviderRouteCapabilities(
      'minimax-fast',
      'minimax-fast:openrouter[parasail]-api',
      ROUTE_CAPABILITIES,
    );

    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toContain(
      '/admin/routing/provider-route-capabilities/minimax-fast/minimax-fast%3Aopenrouter%5Bparasail%5D-api',
    );
    expect(init.method).toBe('PUT');
    expect(JSON.parse(init.body as string)).toEqual(ROUTE_CAPABILITIES);
  });

  it("resetProviderRouteCapabilities DELETEs the route's override", async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ route_id: 'minimax-fast:chutes-api' }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    );

    await resetProviderRouteCapabilities('minimax-fast', 'minimax-fast:chutes-api');

    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toContain(
      '/admin/routing/provider-route-capabilities/minimax-fast/minimax-fast%3Achutes-api',
    );
    expect(init.method).toBe('DELETE');
  });

  it('verifyProviderRouteCandidate POSTs runtime route body to dry-run endpoint', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    );

    const out = await verifyProviderRouteCandidate('minimax-fast', {
      route_type: 'on_demand',
      upstream_provider: 'openrouter',
      openrouter_provider: 'parasail',
      openrouter_sort: null,
      base_url: 'https://openrouter.ai/api/v1',
      api_key_id: 'key-1',
      provider_model_id: 'minimax/minimax-m2.5',
      quota_limit: null,
      concurrency_limit: null,
      weight: 1,
      capabilities: ROUTE_CAPABILITIES,
    });

    expect(out.ok).toBe(true);
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toContain(
      '/admin/routing/provider-route-candidate-verifications/minimax-fast',
    );
    expect(init.method).toBe('POST');
    expect(JSON.parse(init.body as string)).toEqual({
      route_type: 'on_demand',
      upstream_provider: 'openrouter',
      openrouter_provider: 'parasail',
      openrouter_sort: null,
      base_url: 'https://openrouter.ai/api/v1',
      api_key_id: 'key-1',
      provider_model_id: 'minimax/minimax-m2.5',
      quota_limit: null,
      concurrency_limit: null,
      weight: 1,
      capabilities: ROUTE_CAPABILITIES,
    });
  });

  it('deleteProviderRouteCandidate DELETEs runtime provider route', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          model_id: 'minimax-fast',
          strategy: 'routewise',
          provider_options: [],
          routes: [],
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      ),
    );

    const out = await deleteProviderRouteCandidate(
      'minimax-fast',
      'minimax-fast:openrouter[parasail]-api',
    );

    expect(out.routes).toEqual([]);
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toContain(
      '/admin/routing/provider-route-candidates/minimax-fast/minimax-fast%3Aopenrouter%5Bparasail%5D-api',
    );
    expect(init.method).toBe('DELETE');
    // Nothing to confirm: no body at all, so the gateway asks if it must.
    expect(init.body).toBeUndefined();
  });

  it('sends the confirmation of removing a catalog model in the delete body', async () => {
    const gone = () =>
      new Response(
        JSON.stringify({
          model_id: 'minimax-fast',
          strategy: 'routewise',
          provider_options: [],
          routes: [],
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      );
    fetchMock.mockResolvedValueOnce(gone()).mockResolvedValueOnce(gone());

    await deleteProviderRouteCandidate('minimax-fast', 'minimax-fast:minimax-api', 'pw');
    await removeProviderRoute('minimax-fast', 'minimax-fast:featherless-api', '');

    const [candidateUrl, candidateInit] = fetchMock.mock.calls[0];
    expect(String(candidateUrl)).toContain(
      '/admin/routing/provider-route-candidates/minimax-fast/minimax-fast%3Aminimax-api',
    );
    expect(candidateInit.method).toBe('DELETE');
    expect(JSON.parse(String(candidateInit.body))).toEqual({ password: 'pw' });
    const [removalUrl, removalInit] = fetchMock.mock.calls[1];
    expect(String(removalUrl)).toContain('/admin/routing/provider-route-removals/minimax-fast/');
    expect(removalInit.method).toBe('POST');
    // An empty password: a code or a fresh single sign-on confirms instead.
    expect(JSON.parse(String(removalInit.body))).toEqual({ password: '' });
  });

  it('updateProviderRouteStrategy PATCHes model route strategy', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          model_id: 'minimax-fast',
          strategy: 'fixed',
          provider_options: [],
          routes: [
            {
              model_id: 'minimax-fast',
              strategy: 'fixed',
              route_id: 'minimax-fast:featherless-api',
              route_type: 'concurrency',
              provider: 'featherless',
              upstream_provider: 'featherless',
              key_provider: 'featherless',
              base_url: 'https://api.featherless.ai/v1',
              api_key_id: null,
              api_key: {
                id: null,
                provider: 'featherless',
                label: 'Provider default',
                key_prefix: null,
                source: 'default',
              },
              provider_model_id: 'MiniMaxAI/MiniMax-M2.5',
              quota_limit: null,
              endpoint_id: 'minimax-fast:featherless-api',
              yaml_weight: 1,
              effective_weight: 1,
              source: 'yaml',
              updated_at: null,
              updated_by: null,
            },
          ],
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      ),
    );

    const out = await updateProviderRouteStrategy('minimax-fast', 'fixed');

    expect(out.strategy).toBe('fixed');
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toContain('/admin/routing/provider-route-strategies/minimax-fast');
    expect(init.method).toBe('PATCH');
    expect(JSON.parse(init.body as string)).toEqual({ strategy: 'fixed' });
  });
});

describe('routewise settings client', () => {
  it('listRoutewiseSettings scopes the request to an encoded model id', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          model_id: 'org/model',
          settings: [
            {
              key: 'routewise_budget_alpha',
              value: 0.75,
              value_type: 'float',
              default_value: 0.75,
              source: 'global_default',
              overridden: false,
              description: 'RouteWise LP cost budget interpolation',
              min: 0,
              max: 1,
            },
            {
              key: 'routewise_latency_slo_sec',
              value: 2.5,
              value_type: 'float',
              default_value: 3,
              source: 'runtime_override',
              overridden: true,
              description: 'Latency SLO in seconds for Routewise LP decisions',
              min: 0.1,
              max: null,
            },
          ],
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      ),
    );

    const out = await listRoutewiseSettings('org/model');

    expect(out.settings[0]).toMatchObject({
      key: 'routewise_budget_alpha',
      value: 0.75,
      value_type: 'float',
    });
    const [url, init] = fetchMock.mock.calls[0];
    const parsed = new URL(String(url));
    expect(parsed.pathname).toBe('/admin/routewise/model-settings');
    expect(parsed.searchParams.get('model_id')).toBe('org/model');
    expect(String(url)).toContain('model_id=org%2Fmodel');
    expect(init.headers).toBeInstanceOf(Headers);
    expect((init.headers as Headers).get('Authorization')).toMatch(/^Bearer /);
  });

  it('updateRoutewiseSetting PATCHes the model-scoped setting endpoint', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          key: 'routewise_budget_alpha',
          value: 0.4,
          value_type: 'float',
          default_value: 0.75,
          source: 'runtime_override',
          overridden: true,
          description: 'RouteWise LP cost budget interpolation',
          min: 0,
          max: 1,
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      ),
    );

    const out = await updateRoutewiseSetting('org/model', 'routewise_budget_alpha', 0.4);

    expect(out).toMatchObject({
      key: 'routewise_budget_alpha',
      value: 0.4,
      value_type: 'float',
    });
    const [url, init] = fetchMock.mock.calls[0];
    const parsed = new URL(String(url));
    expect(parsed.pathname).toBe('/admin/routewise/model-settings/routewise_budget_alpha');
    expect(parsed.searchParams.get('model_id')).toBe('org/model');
    expect(init.method).toBe('PATCH');
    expect(init.headers).toBeInstanceOf(Headers);
    expect((init.headers as Headers).get('Content-Type')).toBe('application/json');
    expect((init.headers as Headers).get('Authorization')).toMatch(/^Bearer /);
    expect(JSON.parse(init.body as string)).toEqual({ value: 0.4 });
  });

  it('resetRoutewiseSetting DELETEs the model override', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          key: 'routewise_budget_alpha',
          value: 0.55,
          value_type: 'float',
          default_value: 0.55,
          source: 'model_config',
          overridden: false,
          description: 'RouteWise LP cost budget interpolation',
          min: 0,
          max: 1,
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      ),
    );

    const out = await resetRoutewiseSetting('org/model', 'routewise_budget_alpha');

    expect(out).toMatchObject({ value: 0.55, source: 'model_config', overridden: false });
    const [url, init] = fetchMock.mock.calls[0];
    const parsed = new URL(String(url));
    expect(parsed.pathname).toBe('/admin/routewise/model-settings/routewise_budget_alpha');
    expect(parsed.searchParams.get('model_id')).toBe('org/model');
    expect(init.method).toBe('DELETE');
  });

  it('listRoutewiseProbeSamples sends model and endpoint filters', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          samples: [
            {
              model_id: 'minimax-fast',
              endpoint_id: 'minimax-fast:featherless-api',
              ttft_ms: 120,
              ok: true,
              error: null,
              checked_at: '2026-06-22T00:00:00Z',
            },
          ],
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      ),
    );

    const out = await listRoutewiseProbeSamples({
      modelId: 'minimax-fast',
      endpointId: 'minimax-fast:featherless-api',
      sinceSeconds: 3600,
      limit: 20,
    });

    expect(out.samples[0]).toMatchObject({
      model_id: 'minimax-fast',
      endpoint_id: 'minimax-fast:featherless-api',
      ok: true,
    });
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toContain('/admin/routewise/probes?');
    expect(String(url)).toContain('model_id=minimax-fast');
    expect(String(url)).toContain('endpoint_id=minimax-fast%3Afeatherless-api');
    expect(String(url)).toContain('since_seconds=3600');
    expect(String(url)).toContain('limit=20');
    expect(init.headers).toBeInstanceOf(Headers);
    expect((init.headers as Headers).get('Authorization')).toMatch(/^Bearer /);
  });

  it('runRoutewiseProbe POSTs the manual probe payload', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          results: [
            {
              model_id: 'minimax-fast',
              endpoint_id: 'minimax-fast:featherless-api',
              ok: true,
              ttft_ms: 120,
              error: null,
            },
          ],
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      ),
    );

    const out = await runRoutewiseProbe({
      model_id: 'minimax-fast',
      endpoint_id: 'minimax-fast:featherless-api',
      idle_only: false,
    });

    expect(out.results[0]).toMatchObject({
      model_id: 'minimax-fast',
      ok: true,
    });
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toContain('/admin/routewise/probes/run');
    expect(init.method).toBe('POST');
    expect(init.headers).toBeInstanceOf(Headers);
    expect((init.headers as Headers).get('Content-Type')).toBe('application/json');
    expect((init.headers as Headers).get('Authorization')).toMatch(/^Bearer /);
    expect(JSON.parse(init.body as string)).toEqual({
      model_id: 'minimax-fast',
      endpoint_id: 'minimax-fast:featherless-api',
      idle_only: false,
    });
  });
});

describe('routewise decisions client', () => {
  it('getRoutewiseDecisions builds model_id and range query and parses response', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          model_id: 'minimax-fast',
          range: '7d',
          bucket_seconds: 21600,
          total_requests: 512,
          unattributed_requests: 3,
          lp_status_counts: { optimal: 498, cheapest_fallback: 14 },
          selection_share: [
            {
              endpoint: 'minimax-fast:openrouter[wandb]-api',
              provider_type: 'on_demand',
              count: 258,
            },
          ],
          hedge_summary: {
            hedged: 96,
            hedge_rate: 0.1875,
            backup_won: 61,
            backup_win_rate: 0.6354,
            median_hedge_delay_ms: 975.0,
          },
          buckets: [
            {
              bucket_start: '2026-07-01T13:00:00+00:00',
              counts: { 'minimax-fast:openrouter[wandb]-api': 10 },
              hedge: { not_hedged: 10, hedged_primary_won: 2, hedged_backup_won: 1 },
            },
          ],
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      ),
    );

    const out = await getRoutewiseDecisions('minimax-fast', '7d');

    expect(out.bucket_seconds).toBe(21600);
    expect(out.total_requests).toBe(512);
    expect(out.unattributed_requests).toBe(3);
    expect(out.lp_status_counts).toEqual({ optimal: 498, cheapest_fallback: 14 });
    expect(out.selection_share[0].endpoint).toBe('minimax-fast:openrouter[wandb]-api');
    expect(out.hedge_summary.hedged).toBe(96);
    expect(out.hedge_summary.hedge_rate).toBeCloseTo(0.1875);
    expect(out.hedge_summary.backup_win_rate).toBeCloseTo(0.6354);
    expect(out.hedge_summary.median_hedge_delay_ms).toBe(975.0);
    expect(out.buckets[0].counts['minimax-fast:openrouter[wandb]-api']).toBe(10);
    expect(out.buckets[0].hedge).toEqual({
      not_hedged: 10,
      hedged_primary_won: 2,
      hedged_backup_won: 1,
    });

    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toContain('/admin/routewise/decisions?');
    expect(String(url)).toContain('model_id=minimax-fast');
    expect(String(url)).toContain('range=7d');
    expect(init.headers).toBeInstanceOf(Headers);
    expect((init.headers as Headers).get('Authorization')).toMatch(/^Bearer /);
  });
});
