import { describe, expect, it } from 'vitest';

import type { JsonObject } from './documentFields';
import {
  ADMISSIONS,
  FORM_MODEL_KEYS,
  NIMBUS_REMOTE_ROUTERS,
  ROUTERS,
  ROUTE_CAPABILITY_KEYS,
  advancedKeys,
  duplicateModel,
  effectiveRouter,
  modelProblems,
  namedInRefusal,
  newModel,
  nimbusCloudMaxInputTokens,
  nimbusCloudTtft,
  nimbusRemoteRouter,
  otherRouteKeys,
  parseCatalog,
  withNimbusCloudMaxInputTokens,
  withNimbusCloudTtftField,
  withNimbusRemoteRouter,
  withRouter,
} from './modelCatalog';

const nimbusRoute = {
  kind: 'sglang',
  deployment_type: 'self_hosted',
  admission: 'nimbus',
  admission_lease_socket: '/run/nimbus/lease.sock',
};

describe('modelCatalog', () => {
  it('reads a catalog only when it can write it back exactly', () => {
    expect(parseCatalog('')).toEqual({ document: {}, models: [] });
    expect(parseCatalog('{"models": [{"id": "a"}]}')?.models).toEqual([{ id: 'a' }]);
    expect(parseCatalog('[]')).toBeNull();
    expect(parseCatalog('{"models": {}}')).toBeNull();
    expect(parseCatalog('{"models": ["a"]}')).toBeNull();
    expect(parseCatalog('{"models": [{"id": "a", "n": 9007199254740993}]}')).toBeNull();
  });

  it('leaves what a route accepts to the advanced JSON, since Routes edits it', () => {
    const model = {
      id: 'a',
      context_length: 131072,
      max_output_length: 8192,
      input_modalities: ['text', 'image'],
      supports_tools: true,
      supports_structured_output: true,
      reasoning_efforts: ['low', 'high'],
    };
    expect(advancedKeys(model)).toEqual({
      context_length: 131072,
      max_output_length: 8192,
      input_modalities: ['text', 'image'],
      supports_tools: true,
    });
    expect(
      ROUTE_CAPABILITY_KEYS.filter((key) => (FORM_MODEL_KEYS as readonly string[]).includes(key)),
    ).toEqual([]);
    // A new model starts with the gateway's defaults, not a copy of them.
    expect(newModel([])).not.toHaveProperty('context_length');
  });

  it('copies a model under a free id, without its aliases', () => {
    expect(duplicateModel({ id: 'a', aliases: ['x'] }, ['a', 'a-copy'])).toEqual({
      id: 'a-copy-2',
    });
  });

  it('finds what the form can tell is wrong', () => {
    const problems = modelProblems([
      { id: 'a', provider: 'vllm', aliases: ['x'] },
      { id: 'a', provider: 'vllm' },
      { id: '', route: [{ base_url: 'u' }] },
      { id: 'c', provider: 'vllm', aliases: ['x'] },
    ]);
    expect(problems[0]).toBeUndefined();
    expect(problems[1]).toEqual(['Another model already has the id "a".']);
    expect(problems[2]).toEqual([
      'Give the model an id.',
      'Route 1 needs an adapter kind (or the model a provider).',
    ]);
    expect(problems[3]).toEqual(['The alias "x" is already a\'s.']);
  });

  it('spots a refusal naming a model', () => {
    expect(namedInRefusal("bad (model 'a', route 1)", 'a')).toBe(true);
    expect(namedInRefusal("bad (model 'ab')", 'a')).toBe(false);
  });

  it('exposes explicit routers including nimbus, resolves gateway default, and reshapes router_params on switch', () => {
    expect(ROUTERS).toEqual(['fixed', 'routewise', 'nimbus']);
    expect(ADMISSIONS).toEqual(['nimbus']);
    expect(effectiveRouter({ id: 'a' })).toBe('fixed');
    expect(effectiveRouter({ id: 'a' }, 'routewise')).toBe('routewise');
    expect(effectiveRouter({ id: 'a', router: 'nimbus' }, 'routewise')).toBe('nimbus');
    expect(newModel([])).toMatchObject({ id: 'new-model', router: 'fixed' });
    expect(otherRouteKeys({ ...nimbusRoute, extra: 1 })).toEqual(['extra']);

    // routewise -> nimbus nests top-level RouteWise params under router_params.routewise.
    let model: JsonObject = {
      id: 'glm',
      router: 'routewise',
      router_params: { budget_alpha: 0.7, latency_slo_sec: 2.5 },
    };
    model = withRouter(model, 'nimbus');
    expect(model.router).toBe('nimbus');
    expect(model.router_params).toEqual({
      routewise: { budget_alpha: 0.7, latency_slo_sec: 2.5 },
    });

    model = withNimbusCloudTtftField(model, 'fixed_ms', 250);
    model = withNimbusCloudTtftField(model, 'per_input_token_ms', 0.04);
    model = withNimbusCloudMaxInputTokens(model, 131072);
    expect(nimbusCloudTtft(model)).toEqual({ fixed_ms: 250, per_input_token_ms: 0.04 });
    expect(nimbusCloudMaxInputTokens(model)).toBe(131072);
    expect(model.router_params).toEqual({
      routewise: { budget_alpha: 0.7, latency_slo_sec: 2.5 },
      cloud_ttft: { fixed_ms: 250, per_input_token_ms: 0.04 },
      cloud_max_input_tokens: 131072,
    });

    // nimbus -> routewise promotes router_params.routewise back to top level and strips Nimbus keys.
    const backToRoutewise = withRouter(model, 'routewise');
    expect(backToRoutewise.router).toBe('routewise');
    expect(backToRoutewise.router_params).toEqual({ budget_alpha: 0.7, latency_slo_sec: 2.5 });

    // nimbus -> fixed strips Nimbus keys and nested routewise so FixedParams accepts the catalog.
    const asFixed = withRouter(model, 'fixed');
    expect(asFixed.router).toBe('fixed');
    expect(asFixed.router_params).toBeUndefined();

    // fixed -> nimbus and fixed -> routewise strip Fixed-only keys (extra="forbid").
    const fixedWithParams: JsonObject = {
      id: 'm',
      router: 'fixed',
      router_params: { local_fraction: 0.8, hybrid_composition: true },
    };
    expect(withRouter(fixedWithParams, 'nimbus').router_params).toBeUndefined();
    expect(withRouter(fixedWithParams, 'routewise').router_params).toBeUndefined();

    // routewise -> fixed drops RouteWise keys.
    expect(withRouter(backToRoutewise, 'fixed').router_params).toBeUndefined();

    // Switching back to '' (Gateway default) omits router and reshapes for the resolved default.
    const inheritedRoutewise = withRouter(model, '', 'routewise');
    expect(inheritedRoutewise.router).toBeUndefined();
    expect(inheritedRoutewise.router_params).toEqual({ budget_alpha: 0.7, latency_slo_sec: 2.5 });
    const inheritedFixed = withRouter(model, '', 'fixed');
    expect(inheritedFixed.router).toBeUndefined();
    expect(inheritedFixed.router_params).toBeUndefined();
  });

  it('defaults the Nimbus remote pool to Fixed and preserves explicit RouteWise settings', () => {
    expect(NIMBUS_REMOTE_ROUTERS).toEqual(['fixed', 'routewise']);
    const model = { router: 'nimbus' };
    expect(nimbusRemoteRouter(model)).toBe('fixed');
    expect(nimbusRemoteRouter({ router_params: { routewise: null } })).toBe('fixed');

    const enabled = withNimbusRemoteRouter(model, 'routewise');
    expect(enabled.router_params).toEqual({ routewise: {} });
    expect(nimbusRemoteRouter(enabled)).toBe('routewise');
    expect(withRouter({ ...enabled, router: 'fixed' }, 'nimbus')).toEqual(enabled);
    expect(withNimbusRemoteRouter(enabled, 'fixed')).toEqual(model);

    const tuned = {
      ...model,
      router_params: { cloud_max_input_tokens: 1024, routewise: { budget_alpha: 0.4 } },
    };
    expect(withNimbusRemoteRouter(tuned, 'routewise')).toEqual(tuned);
    expect(withNimbusRemoteRouter(tuned, 'fixed').router_params).toEqual({
      cloud_max_input_tokens: 1024,
    });
  });

  it('reports a malformed RouteWise value and replaces it with defaults on opt-in', () => {
    const model = {
      id: 'broken',
      router: 'nimbus',
      router_params: { routewise: false },
    };
    expect(nimbusRemoteRouter(model)).toBe('fixed');
    expect(modelProblems([model])[0]).toContain(
      'Nimbus router_params.routewise must be a JSON object.',
    );
    expect(withNimbusRemoteRouter(model, 'routewise').router_params).toEqual({ routewise: {} });
  });

  it.each(['quota', 'concurrency', ' Concurrency '])(
    'allows %s only on Nimbus remote RouteWise routes',
    (rawType) => {
      const providerType = rawType.trim().toLowerCase();
      const remote = { kind: 'openai_compat', provider_type: rawType };
      const model = {
        id: 'chat',
        router: 'nimbus',
        router_params: { cloud_ttft: { fixed_ms: 250, per_input_token_ms: 0.04 }, routewise: null },
        route: [nimbusRoute, remote],
      };
      expect(modelProblems([model])[0]).toEqual([
        `Route 2 uses ${providerType} provider_type, which requires Remote router set to routewise.`,
      ]);
      const enabled = withNimbusRemoteRouter(model, 'routewise');
      expect(modelProblems([enabled])).toEqual({});
      expect(
        modelProblems([
          { ...enabled, route: [{ ...nimbusRoute, provider_type: rawType }, remote] },
        ])[0],
      ).toEqual([`Route 1 with Nimbus admission cannot use ${providerType} provider_type.`]);
    },
  );

  it('flags incompatible router_params keys in modelProblems', () => {
    const problems = modelProblems(
      [
        {
          id: 'fixed-bad',
          provider: 'vllm',
          router: 'fixed',
          router_params: { routewise: { budget_alpha: 0.7 } },
        },
        {
          id: 'rw-bad',
          provider: 'vllm',
          router: 'routewise',
          router_params: { routewise: { budget_alpha: 0.7 }, local_fraction: 0.5 },
        },
        {
          id: 'nimbus-bad',
          router: 'nimbus',
          router_params: {
            cloud_ttft: { fixed_ms: 250, per_input_token_ms: 0.04 },
            latency_slo_sec: 3,
          },
          route: [
            { ...nimbusRoute, base_url: 'http://localhost:30000/v1' },
            { kind: 'zai', base_url: 'https://api.z.ai/v4' },
          ],
        },
        // Omitted router inherits gateway default (routewise), so RouteWise params are valid.
        {
          id: 'inherited-rw',
          provider: 'vllm',
          router_params: { latency_slo_sec: 2 },
        },
      ],
      'routewise',
    );
    expect(problems[0]).toEqual(['Fixed router does not accept router_params keys: routewise.']);
    expect(problems[1]).toEqual([
      'RouteWise router does not accept router_params keys: routewise, local_fraction.',
    ]);
    expect(problems[2]).toEqual([
      'Nimbus router does not accept router_params keys: latency_slo_sec.',
    ]);
    expect(problems[3]).toBeUndefined();
  });

  it.each([
    null,
    '',
    'relative.sock',
    '/tmp/',
    '/tmp/.',
    '/tmp/..',
    '/a://b',
    '/a\0b',
    '/a\nb',
    '/a\x7fb',
  ])('rejects an invalid Nimbus lease socket %j independently of the router', (socket) => {
    const route = { ...nimbusRoute, admission_lease_socket: socket };
    expect(modelProblems([{ id: 'm', router: 'fixed', route: [route] }])[0]).toEqual([
      'Route 1 needs an absolute Unix socket path in Lease socket.',
    ]);
  });

  it('requires a self-hosted SGLang chat route for a lease socket, honoring the model provider', () => {
    const route = { ...nimbusRoute, kind: '' };
    const model = { id: 'm', provider: 'openai_compat', route: [route] };
    expect(modelProblems([model])).toEqual({});
    expect(modelProblems([{ ...model, model_type: 'embedding' }])[0][0]).toContain('chat model');
    expect(modelProblems([{ ...model, model_type: 'completion' }])[0][0]).toContain('chat model');
    expect(modelProblems([{ ...model, provider: 'vllm' }])[0][0]).toContain(
      'sglang or openai_compat',
    );
    const undeclared = { ...route, deployment_type: null };
    expect(modelProblems([{ ...model, route: [undeclared] }])[0][0]).toContain('self_hosted');
    const orphan = { ...route, admission: null };
    expect(modelProblems([{ ...model, route: [orphan] }])[0][0]).toContain(
      'requires Nimbus admission',
    );
  });

  it('validates Nimbus router prerequisites in modelProblems', () => {
    const valid = {
      id: 'glm-nimbus',
      router: 'nimbus',
      router_params: { cloud_ttft: { fixed_ms: 250, per_input_token_ms: 0.04 } },
      route: [
        { ...nimbusRoute, base_url: 'http://host.docker.internal:30000/v1' },
        {
          kind: 'zai',
          base_url: 'https://api.z.ai/v4',
          deployment_type: 'provider_api',
        },
      ],
    };
    const broken = {
      id: 'broken-nimbus',
      router: 'nimbus',
      route: [
        {
          ...nimbusRoute,
          base_url: 'http://10.0.0.5:30000/v1',
          deployment_type: 'provider_api',
        },
      ],
    };
    const missingAdmission = {
      id: 'no-admission',
      router: 'nimbus',
      router_params: { cloud_ttft: { fixed_ms: 0, per_input_token_ms: 0 } },
      route: [{ kind: 'zai', base_url: 'https://api.z.ai/v4' }],
    };

    const problems = modelProblems([valid, broken, missingAdmission]);
    expect(problems[0]).toBeUndefined();
    expect(problems[1]).toEqual([
      'Route 1 with Nimbus admission must use self_hosted deployment.',
      'Nimbus router requires Cloud TTFT fixed (ms) and per token (ms).',
      'Nimbus router requires at least one cloud route without Nimbus admission.',
    ]);
    expect(problems[2]).toEqual([
      'Nimbus router requires at least one route with admission set to nimbus.',
    ]);
  });
});
