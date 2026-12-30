// Shared route builder for both the default 25x10 Admin Routing fixture and the
// 40-model / 470-route (80-row target) stress fixture.
function makeRoute({
  model_id,
  id,
  provider,
  default_base_url,
  selfHosted,
  level,
  weight,
  coverage,
  providerModelId = model_id,
  apiKeyId = null,
  apiKey = null,
}) {
  const capabilities = {
    context_length: 131072,
    max_output_length: 8192,
    input_modalities: ['text'],
    supports_tools: true,
    reasoning_effort_map: { [level]: level },
  };
  return {
    model_id,
    strategy: 'fixed',
    route_id: id,
    endpoint_id: id,
    route_type: 'on_demand',
    provider,
    upstream_provider: provider,
    key_provider: provider,
    provider_model_id: providerModelId,
    base_url: default_base_url,
    deployment_type: selfHosted ? 'self_hosted' : 'provider_api',
    self_hosted: selfHosted,
    api_key_id: apiKeyId,
    api_key: apiKey ?? {
      id: null,
      provider,
      label: 'Provider default',
      key_prefix: null,
      source: 'default',
    },
    quota_limit: null,
    concurrency_limit: null,
    yaml_weight: 1,
    effective_weight: weight,
    source: 'yaml',
    batch_allowed: selfHosted,
    batch_allowed_default: selfHosted,
    batch_allowed_choice: null,
    updated_at: null,
    updated_by: null,
    capabilities,
    capabilities_baseline: capabilities,
    reasoning_effort_mappable: true,
    reasoning_effort_source: 'configured',
    reasoning_efforts_published: [level],
    reasoning_included: weight > 0,
    model_reasoning_efforts_published: ['high', 'low'],
    model_reasoning_coverage: coverage,
  };
}

const makeWeights = (routes) =>
  routes.map(({ model_id, strategy, endpoint_id, provider, base_url, effective_weight }) => ({
    model_id,
    strategy,
    endpoint_id,
    provider,
    base_url,
    yaml_weight: 1,
    override_weight: effective_weight === 0 ? 0 : null,
    effective_weight,
  }));

// Only the first two routes serve the default level. Saving the remote weight
// changes the coverage shown when the *other* route's editor opens.
const modelIds = Array.from({ length: 25 }, (_, i) => 'bench-' + String(i + 1).padStart(2, '0'));
const providers = Array.from({ length: 10 }, (_, i) => (i ? `remote-${i}` : 'local'));
const [firstModel, model] = modelIds;

export const routing = {
  firstModel,
  model,
  targetEndpoint: `${model}:${providers[1]}`,
  siblingEndpoint: `${model}:${providers[0]}`,
  siblingProvider: providers[0],
  routesPerModel: providers.length,
  modelCount: modelIds.length,
};

const providerOptions = providers.map((provider, i) => ({
  provider,
  label: i ? `Cloud ${i}` : 'Local',
  kind: 'openai_compat',
  key_provider: provider,
  default_base_url: `https://${provider}.example.test/v1`,
  route_types: ['on_demand'],
  serves_without_key: !i,
}));

export function routingSnapshot(saved) {
  const routes = modelIds.flatMap((model_id) => {
    const disabled = saved && model_id === model;
    const coverage = {
      default_effort: 'high',
      levels: [
        { effort: 'high', local: 1, cloud: disabled ? 0 : 1 },
        { effort: 'low', local: 0, cloud: providers.length - 2 },
      ],
    };
    return providerOptions.map(({ provider, default_base_url }, i) =>
      makeRoute({
        model_id,
        id: `${model_id}:${provider}`,
        provider,
        default_base_url,
        selfHosted: !i,
        level: i < 2 ? 'high' : 'low',
        weight: disabled && i === 1 ? 0 : 1,
        coverage,
      }),
    );
  });
  return {
    all: { provider_options: providerOptions, openrouter_provider_options: [], routes },
    weights: makeWeights(routes),
  };
}

// Stress fixture: 40 models, 470 routes (one 80-row target, 39 10-row models).
const stressModelIds = Array.from(
  { length: 40 },
  (_, i) => 'bench-' + String(i + 1).padStart(2, '0'),
);
const [stressFirstModel, stressTargetModel] = stressModelIds;
const stressOpenRouterOptions = [
  { provider: 'deepinfra', label: 'DeepInfra' },
  { provider: 'together', label: 'Together' },
];
const stressProviderOptions = [
  providerOptions[0],
  {
    provider: 'openrouter',
    label: 'OpenRouter',
    kind: 'openrouter',
    key_provider: 'openrouter',
    default_base_url: 'https://openrouter.ai/api/v1',
    route_types: ['on_demand'],
    serves_without_key: false,
  },
  ...providerOptions.slice(2),
];

export const routingStress = {
  firstModel: stressFirstModel,
  model: stressTargetModel,
  comparisonModel: stressFirstModel,
  firstEndpoint: `${stressTargetModel}:local-01`,
  editEndpoint: `${stressTargetModel}:openrouter-02`,
  editProvider: 'openrouter',
  editProviderModelId: `bench/${stressTargetModel}`,
  editApiKeyId: 'bench-key-openrouter',
  editApiKeyLabel: 'Stress key ready',
  editApiKeyPrefix: 'sk-live-bench',
  editApiKeyOptionText: 'Stress key ready · sk-live-bench (database)',
  modelCount: stressModelIds.length,
  comparisonRoutesPerModel: 10,
  targetRoutesPerModel: 80,
  totalRoutes: 80 + (stressModelIds.length - 1) * 10,
};

export function routingStressSnapshot() {
  const routes = stressModelIds.flatMap((model_id) => {
    const count =
      model_id === stressTargetModel
        ? routingStress.targetRoutesPerModel
        : routingStress.comparisonRoutesPerModel;
    const coverage = {
      default_effort: 'high',
      levels: [
        { effort: 'high', local: 1, cloud: 1 },
        { effort: 'low', local: 0, cloud: count - 2 },
      ],
    };
    return Array.from({ length: count }, (_, i) => {
      const option =
        i < 2
          ? stressProviderOptions[i]
          : stressProviderOptions[2 + ((i - 2) % (stressProviderOptions.length - 2))];
      const id = `${model_id}:${option.provider}-${String(i + 1).padStart(2, '0')}`;
      const isEditTarget = id === routingStress.editEndpoint;
      return makeRoute({
        model_id,
        id,
        provider: option.provider,
        default_base_url: option.default_base_url,
        selfHosted: i === 0,
        level: i < 2 ? 'high' : 'low',
        weight: 1,
        coverage,
        providerModelId: option.provider === 'openrouter' ? `bench/${model_id}` : model_id,
        // Configured api_key_id whose display label/prefix arrives only from
        // GET /admin/provider-keys (absent from the route list payload).
        apiKeyId: isEditTarget ? routingStress.editApiKeyId : null,
        apiKey: isEditTarget
          ? {
              id: routingStress.editApiKeyId,
              provider: option.provider,
              label: 'Stored route key',
              key_prefix: 'sk-route-list',
              source: 'database',
            }
          : null,
      });
    });
  });
  return {
    all: {
      provider_options: stressProviderOptions,
      openrouter_provider_options: stressOpenRouterOptions,
      routes,
    },
    weights: makeWeights(routes),
  };
}

export function getFixtureMeta(scenario = 'admin-routing') {
  return scenario === 'admin-routing-stress'
    ? {
        name: 'admin-routing-stress',
        models: routingStress.modelCount,
        routes: routingStress.totalRoutes,
        targetRoutes: routingStress.targetRoutesPerModel,
        comparisonRoutes: routingStress.comparisonRoutesPerModel,
      }
    : {
        name: 'admin-routing',
        models: routing.modelCount,
        routes: routing.modelCount * routing.routesPerModel,
        targetRoutes: routing.routesPerModel,
      };
}
