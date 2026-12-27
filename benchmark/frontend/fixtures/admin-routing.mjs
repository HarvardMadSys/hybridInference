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
    return providerOptions.map(({ provider, default_base_url }, i) => {
      const id = `${model_id}:${provider}`;
      const level = i < 2 ? 'high' : 'low';
      const weight = disabled && i === 1 ? 0 : 1;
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
        provider_model_id: model_id,
        base_url: default_base_url,
        deployment_type: i ? 'provider_api' : 'self_hosted',
        self_hosted: !i,
        api_key_id: null,
        api_key: {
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
        batch_allowed: !i,
        batch_allowed_default: !i,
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
    });
  });
  const weights = routes.map(
    ({ model_id, strategy, endpoint_id, provider, base_url, effective_weight }) => ({
      model_id,
      strategy,
      endpoint_id,
      provider,
      base_url,
      yaml_weight: 1,
      override_weight: effective_weight === 0 ? 0 : null,
      effective_weight,
    }),
  );
  return {
    all: { provider_options: providerOptions, openrouter_provider_options: [], routes },
    weights,
  };
}

// Stress fixture: 40 models, 470 routes total — one target model with 80 routes
// and 39 comparison models with 10 routes each.
const stressModelIds = Array.from(
  { length: 40 },
  (_, i) => 'bench-' + String(i + 1).padStart(2, '0'),
);
const stressProviders = [
  'local',
  'openrouter',
  ...Array.from({ length: 8 }, (_, i) => `remote-${i + 2}`),
];
const [stressFirstModel, stressTargetModel] = stressModelIds;
const stressOpenRouterOptions = [
  { provider: 'deepinfra', label: 'DeepInfra' },
  { provider: 'together', label: 'Together' },
  { provider: 'fireworks', label: 'Fireworks' },
];

const stressProviderOptions = stressProviders.map((provider, i) => {
  if (i === 0) {
    return {
      provider,
      label: 'Local',
      kind: 'openai_compat',
      key_provider: provider,
      default_base_url: 'https://local.example.test/v1',
      route_types: ['on_demand'],
      serves_without_key: true,
    };
  }
  if (provider === 'openrouter') {
    return {
      provider: 'openrouter',
      label: 'OpenRouter',
      kind: 'openrouter',
      key_provider: 'openrouter',
      default_base_url: 'https://openrouter.ai/api/v1',
      route_types: ['on_demand'],
      serves_without_key: false,
    };
  }
  return {
    provider,
    label: `Cloud ${i}`,
    kind: 'openai_compat',
    key_provider: provider,
    default_base_url: `https://${provider}.example.test/v1`,
    route_types: ['on_demand'],
    serves_without_key: false,
  };
});

export const routingStress = {
  firstModel: stressFirstModel,
  model: stressTargetModel,
  comparisonModel: stressFirstModel,
  firstEndpoint: `${stressTargetModel}:local-01`,
  editEndpoint: `${stressTargetModel}:openrouter-02`,
  editProvider: 'openrouter',
  editProviderModelId: `bench/${stressTargetModel}`,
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
        i === 0
          ? stressProviderOptions[0]
          : i === 1
            ? stressProviderOptions[1]
            : stressProviderOptions[2 + ((i - 2) % (stressProviderOptions.length - 2))];
      const { provider, default_base_url } = option;
      const suffix = String(i + 1).padStart(2, '0');
      const id = `${model_id}:${provider}-${suffix}`;
      const level = i < 2 ? 'high' : 'low';
      const isOpenRouter = provider === 'openrouter';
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
        openrouter_provider: null,
        openrouter_sort: null,
        key_provider: provider,
        provider_model_id: isOpenRouter ? `bench/${model_id}` : model_id,
        base_url: default_base_url,
        deployment_type: i === 0 ? 'self_hosted' : 'provider_api',
        self_hosted: i === 0,
        api_key_id: null,
        api_key: {
          id: null,
          provider,
          label: 'Provider default',
          key_prefix: null,
          source: 'default',
        },
        quota_limit: null,
        concurrency_limit: null,
        yaml_weight: 1,
        effective_weight: 1,
        source: 'yaml',
        batch_allowed: i === 0,
        batch_allowed_default: i === 0,
        batch_allowed_choice: null,
        updated_at: null,
        updated_by: null,
        capabilities,
        capabilities_baseline: capabilities,
        reasoning_effort_mappable: true,
        reasoning_effort_source: 'configured',
        reasoning_efforts_published: [level],
        reasoning_included: true,
        model_reasoning_efforts_published: ['high', 'low'],
        model_reasoning_coverage: coverage,
      };
    });
  });
  const weights = routes.map(
    ({ model_id, strategy, endpoint_id, provider, base_url, effective_weight }) => ({
      model_id,
      strategy,
      endpoint_id,
      provider,
      base_url,
      yaml_weight: 1,
      override_weight: null,
      effective_weight,
    }),
  );
  return {
    all: {
      provider_options: stressProviderOptions,
      openrouter_provider_options: stressOpenRouterOptions,
      routes,
    },
    weights,
  };
}

export function getFixtureMeta(scenario = 'admin-routing') {
  if (scenario === 'admin-routing-stress') {
    return {
      name: 'admin-routing-stress',
      models: routingStress.modelCount,
      routes: routingStress.totalRoutes,
      targetRoutes: routingStress.targetRoutesPerModel,
      comparisonRoutes: routingStress.comparisonRoutesPerModel,
    };
  }
  return {
    name: 'admin-routing',
    models: routing.modelCount,
    routes: routing.modelCount * routing.routesPerModel,
    targetRoutes: routing.routesPerModel,
  };
}
