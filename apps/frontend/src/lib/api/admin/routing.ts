import { fetchWithAuth, jsonOrThrow } from '../client';
import { config } from '@/config/env';
import type { Role } from '../admin';

const API_BASE = config.apiBase;

export interface RouteWeight {
  model_id: string;
  strategy: string;
  endpoint_id: string;
  provider: string;
  base_url: string | null;
  yaml_weight: number;
  override_weight: number | null;
  effective_weight: number;
}

interface ListRouteWeightsResponse {
  routes: RouteWeight[];
}

export type RoutewiseSettingValue = string | number | boolean | null;
export type RoutewiseSettingSource = 'runtime_override' | 'model_config' | 'global_default';

export interface RoutewiseSettingItem {
  key: string;
  value: RoutewiseSettingValue;
  value_type: string;
  default_value: RoutewiseSettingValue;
  source: RoutewiseSettingSource;
  overridden: boolean;
  description: string;
  min?: number | null;
  max?: number | null;
}

interface ListRoutewiseSettingsResponse {
  model_id: string;
  settings: RoutewiseSettingItem[];
}

export interface RoutewiseProbeSampleItem {
  model_id: string;
  endpoint_id: string;
  ttft_ms: number | null;
  ok: boolean;
  error: string | null;
  checked_at: string;
}

interface ListRoutewiseProbeSamplesResponse {
  samples: RoutewiseProbeSampleItem[];
}

interface ListRoutewiseProbeSamplesOptions {
  modelId?: string;
  endpointId?: string;
  sinceSeconds?: number;
  limit?: number;
}

interface RunRoutewiseProbeRequest {
  model_id?: string | null;
  endpoint_id?: string | null;
  idle_only?: boolean;
}

export interface RoutewiseProbeRunResult {
  model_id: string;
  endpoint_id: string;
  ok: boolean;
  ttft_ms: number | null;
  error: string | null;
}

export interface RunRoutewiseProbeResponse {
  results: RoutewiseProbeRunResult[];
}

export async function listRouteWeights(): Promise<RouteWeight[]> {
  const resp = await fetchWithAuth(API_BASE, '/admin/routing/weights');
  const data = await jsonOrThrow<ListRouteWeightsResponse>(resp);
  return data.routes;
}

export async function setRouteWeight(
  modelId: string,
  endpointId: string,
  weight: number,
): Promise<RouteWeight> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/routing/weights/${encodeURIComponent(modelId)}/${encodeURIComponent(endpointId)}`,
    {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ weight }),
    },
  );
  return jsonOrThrow<RouteWeight>(resp);
}

export async function clearRouteWeight(modelId: string, endpointId: string): Promise<RouteWeight> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/routing/weights/${encodeURIComponent(modelId)}/${encodeURIComponent(endpointId)}`,
    { method: 'DELETE' },
  );
  return jsonOrThrow<RouteWeight>(resp);
}

/** One model's queue-offload route: a reserved route for requests left waiting too long. */
export interface OffloadRoute {
  model_id: string;
  route_id: string;
  wait_seconds: number;
  /**
   * How many streaming requests a local engine of the model may have been sent
   * without a first token before the gateway holds the rest in line; null sends
   * every request straight to the engine.
   */
  engine_queue_limit: number | null;
  /**
   * The largest estimated prompt, in tokens, the offload route may be sent; a
   * longer request is served only by the model's other routes. Null is no limit.
   */
  max_input_tokens: number | null;
  endpoint_id: string | null;
  active: boolean;
  inactive_reason: string | null;
  updated_at: string | null;
  updated_by: string | null;
}

interface ListOffloadRoutesResponse {
  /**
   * False while UPSTREAM_CONCURRENCY_ENABLED is off: nothing queues for a remote
   * route. A local engine under an engine queue limit still holds its requests.
   */
  queue_enabled: boolean;
  /** The outbound queue's acquire timeout: the longest a request waits in that queue. */
  max_wait_seconds: number;
  offload_routes: OffloadRoute[];
}

interface ModelOffloadRouteResponse {
  model_id: string;
  offload: OffloadRoute | null;
}

export async function listOffloadRoutes(): Promise<ListOffloadRoutesResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/routing/offload-routes');
  return jsonOrThrow<ListOffloadRoutesResponse>(resp);
}

/** The optional limits of an offload policy. A null or absent one is off. */
interface OffloadRouteLimits {
  engineQueueLimit?: number | null;
  maxInputTokens?: number | null;
}

/**
 * Replace one model's offload policy. The policy is replaced whole, so a limit
 * left out of `limits` is turned off.
 */
export async function setOffloadRoute(
  modelId: string,
  routeId: string,
  waitSeconds: number,
  limits: OffloadRouteLimits = {},
): Promise<ModelOffloadRouteResponse> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/routing/offload-routes/${encodeURIComponent(modelId)}`,
    {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        route_id: routeId,
        wait_seconds: waitSeconds,
        engine_queue_limit: limits.engineQueueLimit ?? null,
        max_input_tokens: limits.maxInputTokens ?? null,
      }),
    },
  );
  return jsonOrThrow<ModelOffloadRouteResponse>(resp);
}

export async function clearOffloadRoute(modelId: string): Promise<ModelOffloadRouteResponse> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/routing/offload-routes/${encodeURIComponent(modelId)}`,
    { method: 'DELETE' },
  );
  return jsonOrThrow<ModelOffloadRouteResponse>(resp);
}

export async function listRoutewiseSettings(
  modelId: string,
): Promise<ListRoutewiseSettingsResponse> {
  const params = new URLSearchParams({ model_id: modelId });
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/routewise/model-settings?${params.toString()}`,
  );
  return jsonOrThrow<ListRoutewiseSettingsResponse>(resp);
}

export async function updateRoutewiseSetting(
  modelId: string,
  key: string,
  value: RoutewiseSettingValue,
): Promise<RoutewiseSettingItem> {
  const params = new URLSearchParams({ model_id: modelId });
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/routewise/model-settings/${encodeURIComponent(key)}?${params.toString()}`,
    {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ value }),
    },
  );
  return jsonOrThrow<RoutewiseSettingItem>(resp);
}

export async function resetRoutewiseSetting(
  modelId: string,
  key: string,
): Promise<RoutewiseSettingItem> {
  const params = new URLSearchParams({ model_id: modelId });
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/routewise/model-settings/${encodeURIComponent(key)}?${params.toString()}`,
    { method: 'DELETE' },
  );
  return jsonOrThrow<RoutewiseSettingItem>(resp);
}

export async function listRoutewiseProbeSamples(
  opts: ListRoutewiseProbeSamplesOptions = {},
): Promise<ListRoutewiseProbeSamplesResponse> {
  const params = new URLSearchParams();
  if (opts.modelId) params.set('model_id', opts.modelId);
  if (opts.endpointId) params.set('endpoint_id', opts.endpointId);
  if (opts.sinceSeconds !== undefined) params.set('since_seconds', String(opts.sinceSeconds));
  if (opts.limit !== undefined) params.set('limit', String(opts.limit));
  const suffix = params.toString() ? `?${params.toString()}` : '';
  const resp = await fetchWithAuth(API_BASE, `/admin/routewise/probes${suffix}`);
  return jsonOrThrow<ListRoutewiseProbeSamplesResponse>(resp);
}

export async function runRoutewiseProbe(
  payload: RunRoutewiseProbeRequest,
): Promise<RunRoutewiseProbeResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/routewise/probes/run', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  return jsonOrThrow<RunRoutewiseProbeResponse>(resp);
}

// ========================================
// RouteWise Decisions (aggregate selection distribution per model)
// ========================================

export type DecisionsRange = '24h' | '7d' | '30d';
export type RoutewiseDecisionsRange = DecisionsRange;

export interface RoutewiseSelectionShareItem {
  endpoint: string;
  provider_type: string;
  count: number;
}

// Hedge outcome counts over ALL routewise rows in one bucket. The three counts
// partition every routewise row: not_hedged + hedged_primary_won +
// hedged_backup_won == total routewise rows in the bucket.
export interface RoutewiseDecisionBucketHedge {
  not_hedged: number;
  hedged_primary_won: number;
  hedged_backup_won: number;
}

export interface RoutewiseDecisionBucket {
  bucket_start: string; // ISO8601 UTC
  counts: Record<string, number>; // endpoint -> selection count in the bucket (attributed only)
  hedge: RoutewiseDecisionBucketHedge;
}

// Window-level hedge KPIs. hedge_rate is over all requests; backup_win_rate is
// over hedged requests.
export interface RoutewiseHedgeSummary {
  hedged: number;
  hedge_rate: number;
  backup_won: number;
  backup_win_rate: number;
}

export interface RoutewiseDecisionsResponse {
  model_id: string;
  range: RoutewiseDecisionsRange;
  bucket_seconds: number;
  total_requests: number;
  selection_share: RoutewiseSelectionShareItem[];
  hedge_summary: RoutewiseHedgeSummary;
  buckets: RoutewiseDecisionBucket[];
}

export async function getRoutewiseDecisions(
  modelId: string,
  range: RoutewiseDecisionsRange = '24h',
): Promise<RoutewiseDecisionsResponse> {
  const params = new URLSearchParams({ model_id: modelId, range });
  const resp = await fetchWithAuth(API_BASE, `/admin/routewise/decisions?${params.toString()}`);
  return jsonOrThrow<RoutewiseDecisionsResponse>(resp);
}

// ========================================
// Provider Routes (admin-managed runtime route targets)
// ========================================

/**
 * Which key a route sends. `'none'`: no key at all, for a route of a custom
 * provider connected without one.
 */
type ProviderRouteKeySource = 'default' | 'db' | 'env' | 'missing' | 'none';
export type ProviderRouteSource = 'yaml' | 'override' | 'runtime';
export type RouteDeploymentType = 'self_hosted' | 'provider_api';

export interface ProviderRouteApiKeyRef {
  id: string | null;
  provider: string;
  label: string | null;
  key_prefix: string | null;
  source: ProviderRouteKeySource;
}

export interface ProviderRouteOption {
  provider: string;
  label: string;
  kind: string;
  key_provider: string;
  default_base_url: string;
  /**
   * Route types this deployment allows the target to be added as, in display
   * order (the gateway's PROVIDER_ROUTE_TYPES policy). Absent means unrestricted.
   */
  route_types?: ProviderRouteType[];
  /**
   * A custom provider that serves without a key now: a route that picks no
   * key of its own sends none.
   */
  serves_without_key?: boolean;
}

export interface OpenRouterProviderOption {
  provider: string;
  label: string;
}

export type OpenRouterSortPolicy = 'price' | 'throughput' | 'latency';

export interface ProviderRoute {
  currency?: 'USD' | 'CNY';
  model_id: string;
  strategy: string;
  configured_strategy?: string | null;
  remote_strategy?: 'fixed' | 'routewise' | null;
  route_id: string;
  route_type: string;
  provider: string;
  upstream_provider: string;
  openrouter_provider?: string | null;
  openrouter_sort?: OpenRouterSortPolicy | null;
  key_provider: string;
  base_url: string;
  deployment_type?: RouteDeploymentType;
  self_hosted?: boolean;
  admission?: 'nimbus' | null;
  admission_lease_socket?: string | null;
  nimbus_instance_id?: string | null;
  api_key_id: string | null;
  api_key: ProviderRouteApiKeyRef;
  provider_model_id: string | null;
  quota_limit: number | null;
  concurrency_limit: number | null;
  quota_current_limit?: number | null;
  quota_used?: number | null;
  quota_remaining?: number | null;
  quota_reset_at?: string | null;
  endpoint_id: string;
  yaml_weight: number;
  effective_weight: number;
  source: ProviderRouteSource;
  override_applied?: boolean;
  /** Disabled by an admin: kept with its weights, selected by nothing. */
  disabled?: boolean;
  /** A config route deleted from this deployment; listed so it can be restored. */
  removed?: boolean;
  /**
   * Whether batch work may use the route: the admin's choice
   * (`batch_allowed_choice`) or, without one, its locality
   * (`batch_allowed_default`: true for a server the gateway runs itself).
   */
  batch_allowed: boolean;
  batch_allowed_default: boolean;
  batch_allowed_choice: boolean | null;
  updated_at: string | null;
  updated_by: string | null;
  /** What the route serves with now. */
  capabilities?: RouteCapabilities;
  /** What it has from models.yaml or its creation; differs only while overridden. */
  capabilities_baseline?: RouteCapabilities;
  capabilities_overridden?: boolean;
  /** Whether this route's adapter sends `reasoning_effort`, so a map can apply. */
  reasoning_effort_mappable?: boolean;
  /** The public levels the live route delivers; `null` when unknown. */
  reasoning_efforts_published?: string[] | null;
  /** Legacy intersection or strict union published by the current worker. */
  model_reasoning_efforts_published?: string[] | null;
  /** Present only for strict models. Includes enabled, interactive routes. */
  model_reasoning_coverage?: {
    default_effort: string | null;
    levels: { effort: string; local: number; cloud: number }[];
  };
  reasoning_included?: boolean;
  reasoning_effort_source?: 'preset' | 'override' | 'configured' | 'unknown';
  reasoning_effort_preset_label?: string | null;
}

/** A route's context window, output cap, input modalities and tool support, as served. */
export interface RouteCapabilities {
  context_length: number;
  max_output_length: number;
  input_modalities: string[];
  supports_tools: boolean;
  /**
   * Public level -> the value the upstream receives as `reasoning_effort`, in
   * the order the levels are offered; `null` when the route has none.
   */
  reasoning_effort_map?: Record<string, string> | null;
}

interface ListProviderRoutesResponse {
  currency?: 'USD' | 'CNY';
  model_id?: string;
  strategy?: string;
  configured_strategy?: string | null;
  remote_strategy?: 'fixed' | 'routewise' | null;
  provider_options: ProviderRouteOption[];
  openrouter_provider_options?: OpenRouterProviderOption[];
  routes: ProviderRoute[];
}

interface ListOpenRouterProviderOptionsResponse {
  provider_model_id: string;
  providers: OpenRouterProviderOption[];
}

/**
 * A route edit's capability change, saved in the same request as its other
 * fields. Leave both out to keep the capabilities; `reset_capabilities` clears
 * the values set in the console, so the route follows its defaults again.
 */
type RouteCapabilityEdit =
  | { capabilities?: undefined; reset_capabilities?: undefined }
  | { capabilities: RuntimeModelCapabilities; reset_capabilities?: undefined }
  | { capabilities?: undefined; reset_capabilities: true };

/**
 * The signed-in administrator's confirmation of a route save that sends the
 * provider's stored keys to a host, port or scheme none of its routes uses, or
 * that creates a model accounts other than administrators may use: the
 * password, or `''` when a code or a fresh single sign-on confirms instead.
 * Sent only once the gateway asks (`ADMIN_CONFIRMATION_REQUIRED`).
 */
interface RouteSaveConfirmation {
  password?: string;
}

interface UpdateProviderRoutePayload {
  upstream_provider: string;
  openrouter_provider?: string | null;
  openrouter_sort?: OpenRouterSortPolicy | null;
  base_url: string;
  deployment_type?: RouteDeploymentType;
  api_key_id?: string | null;
  provider_model_id?: string | null;
  quota_limit?: number | null;
  concurrency_limit?: number | null;
}

/**
 * A routing policy the console can set. A model's `strategy` can also name a
 * router only its catalog entry sets (`nimbus`), which the console shows but
 * does not set.
 */
export type ProviderRouteStrategy = 'fixed' | 'routewise';
export type SwitchableRouteStrategy = ProviderRouteStrategy | 'nimbus';

export type ProviderRouteType = 'quota' | 'concurrency' | 'on_demand';

interface CreateProviderRoutePayload {
  route_type: ProviderRouteType;
  upstream_provider: string;
  openrouter_provider?: string | null;
  openrouter_sort?: OpenRouterSortPolicy | null;
  base_url: string;
  deployment_type?: RouteDeploymentType;
  api_key_id?: string | null;
  provider_model_id: string;
  quota_limit?: number | null;
  concurrency_limit?: number | null;
  weight: number;
  /** Each route declares its own; a new route never takes the first route's. */
  capabilities: RuntimeModelCapabilities;
}

/**
 * Edit of a runtime-added route, applied in place. A field left out keeps the
 * route's value; sending the target (provider, base URL, key, provider model
 * ID) replaces it whole, and the gateway checks a changed target upstream
 * before saving it.
 */
interface UpdateProviderRouteCandidatePayload {
  upstream_provider?: string;
  openrouter_provider?: string | null;
  openrouter_sort?: OpenRouterSortPolicy | null;
  base_url?: string;
  deployment_type?: RouteDeploymentType;
  api_key_id?: string | null;
  provider_model_id?: string;
  quota_limit?: number | null;
  concurrency_limit?: number | null;
}

/** What a route accepts; every field is required when it is declared or edited. */
export interface RuntimeModelCapabilities {
  context_length: number;
  max_output_length: number;
  /** `text`, plus any of `image`, `audio` and `video`. */
  input_modalities: string[];
  supports_tools: boolean;
  /**
   * Optional: `null` (or absent) keeps the route's own map from models.yaml or
   * its creation; a map replaces it. Keys are public levels, values upstream.
   */
  reasoning_effort_map?: Record<string, string> | null;
}

interface CreateProviderRouteModelPayload extends CreateProviderRoutePayload {
  currency?: 'USD' | 'CNY';
  model_id: string;
  strategy: ProviderRouteStrategy;
  required_role?: Role;
  /** Legacy USD price strings; a native-currency runtime sends `prices` with `currency`. */
  pricing?: Record<string, string>;
  prices?: Record<string, string>;
}

interface VerifyProviderRouteResponse {
  ok: boolean;
}

export async function listProviderRoutes(): Promise<ListProviderRoutesResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/routing/provider-routes');
  return jsonOrThrow<ListProviderRoutesResponse>(resp);
}

export async function listModelProviderRoutes(
  modelId: string,
): Promise<ListProviderRoutesResponse> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/routing/provider-routes/${encodeURIComponent(modelId)}`,
  );
  const data = await jsonOrThrow<ListProviderRoutesResponse>(resp);
  // The caller replaces this model's entire group of routes in the catalog.
  if (data.model_id !== modelId || data.routes.some((route) => route.model_id !== modelId)) {
    throw new Error('Received routes for a different model');
  }
  return data;
}

export interface RouteEffortPreset {
  label: string;
  reasoning_effort_map: Record<string, string>;
}

export type RouteEffortPreview =
  | RouteEffortPreset
  | { reasoning_efforts_published: string[] | null };

export async function previewRouteEffortPreset(
  provider: string,
  providerModelId: string,
  baseUrl: string,
  openRouterProvider: string | null,
  modelRoutePath: string | null,
): Promise<RouteEffortPreview | null> {
  const response = await fetchWithAuth(API_BASE, '/admin/routing/reasoning-effort-preset', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      provider,
      provider_model_id: providerModelId,
      base_url: baseUrl,
      openrouter_provider: openRouterProvider,
      model_route_path: modelRoutePath,
    }),
  });
  return jsonOrThrow<RouteEffortPreview | null>(response);
}

export async function listOpenRouterProviderOptions(
  providerModelId: string,
): Promise<ListOpenRouterProviderOptionsResponse> {
  const params = new URLSearchParams({ provider_model_id: providerModelId });
  const resp = await fetchWithAuth(API_BASE, `/admin/routing/openrouter-providers?${params}`);
  return jsonOrThrow<ListOpenRouterProviderOptionsResponse>(resp);
}

export async function updateProviderRouteStrategy(
  modelId: string,
  strategy: SwitchableRouteStrategy,
): Promise<ListProviderRoutesResponse> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/routing/provider-route-strategies/${encodeURIComponent(modelId)}`,
    {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ strategy }),
    },
  );
  return jsonOrThrow<ListProviderRoutesResponse>(resp);
}

export async function createProviderRouteModel(
  payload: CreateProviderRouteModelPayload & RouteSaveConfirmation,
): Promise<ProviderRoute> {
  const resp = await fetchWithAuth(API_BASE, '/admin/routing/provider-route-models', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  return jsonOrThrow<ProviderRoute>(resp);
}

export async function verifyProviderRouteModel(
  payload: CreateProviderRouteModelPayload,
): Promise<VerifyProviderRouteResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/routing/provider-route-model-verifications', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  return jsonOrThrow<VerifyProviderRouteResponse>(resp);
}

export async function updateProviderRoute(
  modelId: string,
  routeId: string,
  payload: UpdateProviderRoutePayload & RouteCapabilityEdit & RouteSaveConfirmation,
): Promise<ProviderRoute> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/routing/provider-routes/${encodeURIComponent(modelId)}/${encodeURIComponent(routeId)}`,
    {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        upstream_provider: payload.upstream_provider,
        openrouter_provider: payload.openrouter_provider ?? null,
        openrouter_sort: payload.openrouter_sort ?? null,
        base_url: payload.base_url,
        deployment_type: payload.deployment_type,
        api_key_id: payload.api_key_id ?? null,
        provider_model_id: payload.provider_model_id ?? null,
        quota_limit: payload.quota_limit ?? null,
        concurrency_limit: payload.concurrency_limit ?? null,
        ...(payload.capabilities ? { capabilities: payload.capabilities } : {}),
        ...(payload.reset_capabilities ? { reset_capabilities: true } : {}),
        ...(payload.password !== undefined ? { password: payload.password } : {}),
      }),
    },
  );
  return jsonOrThrow<ProviderRoute>(resp);
}

export async function verifyProviderRoute(
  modelId: string,
  routeId: string,
  payload: UpdateProviderRoutePayload,
): Promise<VerifyProviderRouteResponse> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/routing/provider-route-verifications/${encodeURIComponent(modelId)}/${encodeURIComponent(routeId)}`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        upstream_provider: payload.upstream_provider,
        openrouter_provider: payload.openrouter_provider ?? null,
        openrouter_sort: payload.openrouter_sort ?? null,
        base_url: payload.base_url,
        deployment_type: payload.deployment_type,
        api_key_id: payload.api_key_id ?? null,
        provider_model_id: payload.provider_model_id ?? null,
        quota_limit: payload.quota_limit ?? null,
        concurrency_limit: payload.concurrency_limit ?? null,
      }),
    },
  );
  return jsonOrThrow<VerifyProviderRouteResponse>(resp);
}

export async function createProviderRouteCandidate(
  modelId: string,
  payload: CreateProviderRoutePayload & RouteSaveConfirmation,
): Promise<ProviderRoute> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/routing/provider-route-candidates/${encodeURIComponent(modelId)}`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    },
  );
  return jsonOrThrow<ProviderRoute>(resp);
}

export async function updateProviderRouteCandidate(
  modelId: string,
  routeId: string,
  payload: UpdateProviderRouteCandidatePayload & RouteCapabilityEdit & RouteSaveConfirmation,
): Promise<ProviderRoute> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/routing/provider-route-candidates/${encodeURIComponent(modelId)}/${encodeURIComponent(routeId)}`,
    {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    },
  );
  return jsonOrThrow<ProviderRoute>(resp);
}

/** Set one route's capabilities; they hold until reset and survive restarts. */
export async function updateProviderRouteCapabilities(
  modelId: string,
  routeId: string,
  capabilities: RuntimeModelCapabilities,
): Promise<ProviderRoute> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/routing/provider-route-capabilities/${encodeURIComponent(modelId)}/${encodeURIComponent(routeId)}`,
    {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(capabilities),
    },
  );
  return jsonOrThrow<ProviderRoute>(resp);
}

/** Return one route to the capabilities it has from models.yaml or its creation. */
export async function resetProviderRouteCapabilities(
  modelId: string,
  routeId: string,
): Promise<ProviderRoute> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/routing/provider-route-capabilities/${encodeURIComponent(modelId)}/${encodeURIComponent(routeId)}`,
    { method: 'DELETE' },
  );
  return jsonOrThrow<ProviderRoute>(resp);
}

export async function verifyProviderRouteCandidate(
  modelId: string,
  payload: CreateProviderRoutePayload,
): Promise<VerifyProviderRouteResponse> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/routing/provider-route-candidate-verifications/${encodeURIComponent(modelId)}`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    },
  );
  return jsonOrThrow<VerifyProviderRouteResponse>(resp);
}

export async function deleteProviderRoute(
  modelId: string,
  routeId: string,
): Promise<ProviderRoute> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/routing/provider-routes/${encodeURIComponent(modelId)}/${encodeURIComponent(routeId)}`,
    {
      method: 'DELETE',
    },
  );
  return jsonOrThrow<ProviderRoute>(resp);
}

function providerRoutePath(prefix: string, modelId: string, routeId: string) {
  return `/admin/routing/${prefix}/${encodeURIComponent(modelId)}/${encodeURIComponent(routeId)}`;
}

/** Disable or enable a route of either source; its config and weights are kept. */
export async function updateProviderRouteState(
  modelId: string,
  routeId: string,
  payload: { disabled: boolean },
): Promise<ProviderRoute> {
  const resp = await fetchWithAuth(
    API_BASE,
    providerRoutePath('provider-route-states', modelId, routeId),
    {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    },
  );
  return jsonOrThrow<ProviderRoute>(resp);
}

/**
 * Allow or forbid batch work on a route, or let it follow its locality again
 * (`null`: the gateway's own servers take batch work, cloud routes do not).
 */
export async function updateProviderRouteBatch(
  modelId: string,
  routeId: string,
  payload: { batch_allowed: boolean | null },
): Promise<ProviderRoute> {
  const resp = await fetchWithAuth(
    API_BASE,
    providerRoutePath('provider-route-batch', modelId, routeId),
    {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    },
  );
  return jsonOrThrow<ProviderRoute>(resp);
}

/**
 * The request that deletes a route, carrying the administrator's confirmation
 * when there is one: deleting a catalog model's last route removes the model
 * from the model catalog, which the gateway asks to confirm
 * (`ADMIN_CONFIRMATION_REQUIRED`) until it is sent with `password`, or `''`
 * when a code or a fresh single sign-on confirms instead.
 */
function routeDeletion(method: 'POST' | 'DELETE', password?: string): RequestInit {
  return password === undefined
    ? { method }
    : {
        method,
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ password }),
      };
}

/**
 * Delete a catalog route from this deployment.
 *
 * While the model has another route, Restore brings this one back. Deleting
 * the model's last route removes the model from the stored catalog, once the
 * administrator confirms it with `password`.
 */
export async function removeProviderRoute(
  modelId: string,
  routeId: string,
  password?: string,
): Promise<ListProviderRoutesResponse> {
  const resp = await fetchWithAuth(
    API_BASE,
    providerRoutePath('provider-route-removals', modelId, routeId),
    routeDeletion('POST', password),
  );
  return jsonOrThrow<ListProviderRoutesResponse>(resp);
}

/** Restore a deleted config route, with the edits and weight it had. */
export async function restoreProviderRoute(
  modelId: string,
  routeId: string,
): Promise<ListProviderRoutesResponse> {
  const resp = await fetchWithAuth(
    API_BASE,
    providerRoutePath('provider-route-removals', modelId, routeId),
    { method: 'DELETE' },
  );
  return jsonOrThrow<ListProviderRoutesResponse>(resp);
}

/**
 * Delete a runtime-added route. When it is the last route of a catalog model,
 * the model leaves the model catalog with it, once the administrator confirms
 * that with `password`; a runtime model's last route needs no confirmation.
 */
export async function deleteProviderRouteCandidate(
  modelId: string,
  routeId: string,
  password?: string,
): Promise<ListProviderRoutesResponse> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/routing/provider-route-candidates/${encodeURIComponent(modelId)}/${encodeURIComponent(routeId)}`,
    routeDeletion('DELETE', password),
  );
  return jsonOrThrow<ListProviderRoutesResponse>(resp);
}
