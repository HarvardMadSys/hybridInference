/**
 * Fixtures for the Experiments tab tests: a stored experiment, the list
 * response, a route, a summary and a sample, each with the gateway's field
 * names and overridable per test.
 */
import type {
  Experiment,
  ExperimentLimits,
  ExperimentSample,
  ExperimentSummary,
  ListExperimentsResponse,
  ProviderRoute,
} from '@/lib/api/admin';

export const SOURCE_MODEL = 'glm-4.7';
export const CANDIDATE_ROUTE = 'glm-4.7:candidate-api';

const DAY_MS = 86_400_000;

export const EXPERIMENT_LIMITS: ExperimentLimits = {
  max_experiments: 50,
  max_running_per_source: 3,
  default_expiry_days: 7,
  max_expiry_days: 30,
  max_in_flight: 64,
  shared_capacity_max_in_flight: 2,
  max_timeout_s: 900,
  text_storage_available: true,
};

/** A stopped engine experiment on a route of the source model, expiring in three days. */
export function makeExperiment(overrides: Partial<Experiment> = {}): Experiment {
  return {
    experiment_id: 'glm-candidate',
    name: 'GLM candidate engine',
    notes: '',
    source_model: SOURCE_MODEL,
    variant: {
      kind: 'engine',
      target: { mode: 'route', model: SOURCE_MODEL, route_id: CANDIDATE_ROUTE },
    },
    rate: 0.05,
    sample_by: 'conversation',
    salt: 'stored-salt',
    filters: {
      include_roles: [],
      exclude_roles: [],
      exclude_users: [],
      exclude_projects: [],
      exclude_organizations: [],
      research_consent_only: false,
      stream: 'any',
      source: 'interactive',
      max_prompt_chars: null,
      surfaces: ['chat', 'completions', 'messages', 'responses'],
    },
    caps: { max_in_flight: 4, daily_budget_usd: 10, daily_requests: null, timeout_s: 300 },
    priority: 'lowest',
    store_text: false,
    state: 'stopped',
    expires_at: new Date(Date.now() + 3 * DAY_MS).toISOString(),
    allow_shared_capacity: false,
    version: 3,
    created_at: '2026-12-01T10:00:00Z',
    created_by: 'admin@example.com',
    updated_at: '2026-12-02T10:00:00Z',
    updated_by: 'admin@example.com',
    active: false,
    inactive_reason: 'stopped',
    variant_problem: null,
    warnings: [],
    shadow_endpoints: [CANDIDATE_ROUTE],
    effective_max_in_flight: 4,
    applied_here: true,
    isolation_breaches: {},
    spend_today: { cost_usd: 0.42, copied: 120 },
    ...overrides,
  };
}

export function makeExperimentList(
  overrides: Partial<ListExperimentsResponse> = {},
): ListExperimentsResponse {
  return {
    settings: { enabled: false, max_in_flight: 8, retention_days: 30 },
    snapshot_fresh: true,
    experiments: [makeExperiment()],
    unreadable: [],
    limits: EXPERIMENT_LIMITS,
    ...overrides,
  };
}

/** A route as the routes API lists it: weight 0 unless given. */
export function makeRoute(
  modelId: string,
  routeId: string,
  overrides: Partial<ProviderRoute> = {},
): ProviderRoute {
  const provider = overrides.provider ?? 'vllm';
  return {
    model_id: modelId,
    strategy: 'fixed',
    route_id: routeId,
    route_type: 'on_demand',
    provider,
    upstream_provider: provider,
    key_provider: provider,
    base_url: 'http://10.0.0.5:8000/v1',
    api_key_id: null,
    api_key: {
      id: null,
      provider,
      label: 'Provider default',
      key_prefix: null,
      source: 'default',
    },
    provider_model_id: modelId,
    quota_limit: null,
    concurrency_limit: null,
    endpoint_id: routeId,
    yaml_weight: 0,
    effective_weight: 0,
    source: 'runtime',
    updated_at: null,
    updated_by: null,
    batch_allowed: false,
    batch_allowed_default: false,
    batch_allowed_choice: null,
    ...overrides,
  };
}

/** A day's comparison with one bucket and every section filled. */
export function makeSummary(overrides: Partial<ExperimentSummary> = {}): ExperimentSummary {
  const arm = (p50: number) => ({ n: 90, mean: p50 * 1.1, p50, p90: p50 * 2, p99: p50 * 3 });
  return {
    experiment_id: 'glm-candidate',
    version: null,
    versions: [
      {
        version: 3,
        samples: 100,
        first_at: '2026-12-04T13:00:00Z',
        last_at: '2026-12-05T11:50:00Z',
      },
    ],
    hours: 24,
    since: '2026-12-04T12:00:00Z',
    until: '2026-12-05T12:00:00Z',
    bucket_seconds: 3600,
    generated_at: new Date().toISOString(),
    counts: { sampled: 100, declined: 6, copied: 92, primary_missing: 1, shadow_missing: 2 },
    outcomes: {
      both_ok: 80,
      primary_ok_shadow_failed: 7,
      primary_failed_shadow_ok: 2,
      both_failed: 1,
      aborted: 3,
    },
    success: {
      n: 90,
      primary_rate: 0.9667,
      shadow_rate: 0.9111,
      delta: -0.0556,
      ci95_low: -0.1,
      ci95_high: -0.011,
    },
    metrics: {
      latency_ms: {
        primary: arm(1200),
        shadow: arm(1500),
        delta: { n: 80, mean: 310, median: 290, ci95_low: 250, ci95_high: 370 },
      },
      ttft_ms: {
        primary: arm(300),
        shadow: arm(420),
        delta: { n: 80, mean: 118, median: 110, ci95_low: 90, ci95_high: 146 },
      },
      decode_tps: {
        primary: arm(120),
        shadow: arm(90),
        delta: { n: 25, mean: -30.25, median: -29, ci95_low: -41, ci95_high: -19.5 },
      },
    },
    answers: { compared: 80, identical: 20, finish_reasons_differ: 3 },
    cost: { shadow_usd: 0.42, primary_usd: 1.37 },
    declines: [
      { reason: 'experiment_cap', count: 4 },
      { reason: 'brand_new_reason', count: 2 },
    ],
    shadow_statuses: [
      { status: 'ok', error_class: null, count: 82 },
      { status: 'error', error_class: 'http_503', count: 8 },
    ],
    breakdowns: {
      surface: [
        {
          key: 'chat',
          samples: 70,
          both_ok: 58,
          primary_failed: 2,
          shadow_failed: 6,
          declined: 4,
          latency_delta_ms: 320,
          ttft_delta_ms: 115,
          decode_tps_delta: -31.5,
        },
        {
          key: 'responses',
          samples: 30,
          both_ok: 22,
          primary_failed: 1,
          shadow_failed: 2,
          declined: 2,
          latency_delta_ms: 280,
          ttft_delta_ms: 125,
          decode_tps_delta: null,
        },
      ],
      stream: [
        {
          key: 'true',
          samples: 60,
          both_ok: 50,
          primary_failed: 1,
          shadow_failed: 5,
          declined: 4,
          latency_delta_ms: 340,
          ttft_delta_ms: 120,
          decode_tps_delta: -30.3,
        },
      ],
      primary_endpoint: [
        {
          key: 'glm-4.7:zai-api',
          samples: 100,
          both_ok: 80,
          primary_failed: 3,
          shadow_failed: 8,
          declined: 6,
          latency_delta_ms: 310,
          ttft_delta_ms: 118,
          decode_tps_delta: -30.3,
        },
      ],
      shadow_endpoint: [],
    },
    buckets: [
      {
        start: '2026-12-05T11:00:00Z',
        samples: 100,
        declined: 6,
        shadow_ok: 82,
        shadow_failed: 8,
        primary_failed: 3,
        both_ok: 80,
        primary_latency_p50: 1200,
        shadow_latency_p50: 1500,
        primary_ttft_p50: 300,
        shadow_ttft_p50: 420,
        primary_decode_tps_p50: 120,
        shadow_decode_tps_p50: 90,
      },
    ],
    ...overrides,
  };
}

/** One sample whose two arms both answered, differently. */
export function makeSample(overrides: Partial<ExperimentSample> = {}): ExperimentSample {
  const primary = {
    status_code: 200,
    endpoint_id: 'glm-4.7:zai-api',
    served_model_id: 'glm-4.7',
    latency_ms: 1200,
    ttft_ms: 300,
    prompt_tokens: 120,
    completion_tokens: 80,
    reasoning_tokens: null,
    cache_read_tokens: 64,
    cost_usd: 0.0012,
    finish_reason: 'stop',
    error: null,
    response_chars: 410,
  };
  return {
    id: 1,
    created_at: '2026-12-05T11:30:00Z',
    experiment_version: 3,
    variant_kind: 'engine',
    shadow_request_id: 'shd_0001',
    primary_request_id: 'req_primary_1',
    source_model: SOURCE_MODEL,
    surface: 'chat',
    stream: true,
    request_source: 'interactive',
    user_id: 'user-1',
    credential_owner_id: 'user-1',
    role: 'pro',
    prompt_chars: 900,
    decline_reason: null,
    target_mode: 'route',
    target_model: SOURCE_MODEL,
    target_route_id: CANDIDATE_ROUTE,
    primary,
    shadow: {
      ...primary,
      endpoint_id: CANDIDATE_ROUTE,
      latency_ms: 1500,
      ttft_ms: 420,
      cost_usd: 0.0009,
      response_chars: 388,
      status: 'ok',
      error_class: null,
      started_after_ms: 2,
    },
    answers_identical: false,
    has_text: false,
    metadata: {},
    ...overrides,
  };
}
