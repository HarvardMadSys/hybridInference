import type {
  OpenRouterProviderOption,
  OpenRouterSortPolicy,
  ProviderRoute,
  ProviderRouteOption,
  ProviderRouteStrategy,
  ProviderRouteType,
  Role,
  RouteCapabilities,
  RouteDeploymentType,
  RouteWeight,
  RuntimeModelCapabilities,
  SwitchableRouteStrategy,
} from '@/lib/api/admin';
import { APIError, getErrorMessage } from '@/lib/utils/errors';

import type { CapabilityDraft } from './RouteCapabilityFields';
import {
  OPENROUTER_PROVIDER_AUTO,
  routeOpenRouterProvider,
  routePrimaryProvider,
  routePrimaryUpstreamProvider,
} from './routeTargetLabel';

export type RouteForm = {
  upstreamProvider: string;
  openRouterProvider: string;
  customOpenRouterProvider: string;
  openRouterSort: string;
  baseUrl: string;
  // Null until the admin picks one in this edit: the server then keeps the
  // route's declaration, or infers one from the new host when the endpoint moves.
  deploymentType: RouteDeploymentType | null;
  apiKeyId: string;
  providerModelId: string;
  quotaLimit: string;
  concurrencyLimit: string;
};

export type CreateRouteForm = {
  routeType: ProviderRouteType;
  upstreamProvider: string;
  openRouterProvider: string;
  customOpenRouterProvider: string;
  openRouterSort: string;
  baseUrl: string;
  deploymentType: RouteDeploymentType;
  apiKeyId: string;
  providerModelId: string;
  quotaLimit: string;
  concurrencyLimit: string;
  weight: string;
  pricingPrompt: string;
  pricingCompletion: string;
  pricingCacheReads: string;
  pricingCacheWrites: string;
} & CapabilityDraft;

// A route edit's capability change: set new values, or return to the defaults.
export type CapabilitySave =
  | { capabilities: RuntimeModelCapabilities }
  | { reset_capabilities: true };

export const EMPTY_CREATE_ROUTE_FORM: CreateRouteForm = {
  routeType: 'on_demand',
  upstreamProvider: '',
  openRouterProvider: '',
  customOpenRouterProvider: '',
  openRouterSort: '',
  baseUrl: '',
  deploymentType: 'provider_api',
  apiKeyId: '',
  providerModelId: '',
  quotaLimit: '5000',
  concurrencyLimit: '1',
  weight: '1',
  pricingPrompt: '',
  pricingCompletion: '',
  pricingCacheReads: '',
  pricingCacheWrites: '',
  contextLength: '',
  maxOutputLength: '',
  imageInput: '',
  toolCalling: '',
  otherInputModalities: [],
  effortRows: [],
};

export const OPENROUTER_PROVIDER_CUSTOM = '__custom__';
export const OPENROUTER_ROUTING_AUTO = 'auto';
export const OPENROUTER_ROUTING_SORT_PREFIX = 'sort:';
export const OPENROUTER_ROUTING_PROVIDER_PREFIX = 'provider:';
export const OPENROUTER_AUTO_OPTION: OpenRouterProviderOption = {
  provider: OPENROUTER_PROVIDER_AUTO,
  label: 'Auto',
};
export const OPENROUTER_CUSTOM_OPTION: OpenRouterProviderOption = {
  provider: OPENROUTER_PROVIDER_CUSTOM,
  label: 'Custom...',
};

export const ROUTE_TYPE_LABELS: Record<ProviderRouteType, string> = {
  on_demand: 'On-demand',
  quota: 'Quota',
  concurrency: 'Concurrency',
};

export const ROUTE_TYPE_OPTIONS: Array<{ value: ProviderRouteType; label: string }> = (
  Object.keys(ROUTE_TYPE_LABELS) as ProviderRouteType[]
).map((value) => ({ value, label: ROUTE_TYPE_LABELS[value] }));

export const routeTypeLabel = (value: string) =>
  ROUTE_TYPE_LABELS[value as ProviderRouteType] ?? value;

export const STRATEGY_LABELS: Record<ProviderRouteStrategy, string> = {
  fixed: 'Fixed',
  routewise: 'RouteWise',
};

export const OPENROUTER_PROVIDER_SLUG_RE = /^[A-Za-z0-9_.-]+(?:\/[A-Za-z0-9_.-]+)*$/;

export const OPENROUTER_SORT_ROUTING_OPTIONS: Array<{
  value: `${typeof OPENROUTER_ROUTING_SORT_PREFIX}${OpenRouterSortPolicy}`;
  label: string;
}> = [
  { value: 'sort:price', label: 'Sort by price' },
  { value: 'sort:throughput', label: 'Sort by throughput' },
  { value: 'sort:latency', label: 'Sort by latency' },
];

export const EMPTY_PROVIDER_ROUTES: ProviderRoute[] = [];
export const EMPTY_OPENROUTER_PROVIDER_OPTIONS: OpenRouterProviderOption[] = [];

export const MODEL_ROLE_OPTIONS: Array<{ value: Role; label: string }> = [
  { value: 'admin', label: 'Admin only' },
  { value: 'internal', label: 'Internal and admins' },
  { value: 'pro', label: 'Pro, internal, and admins' },
  { value: 'free', label: 'All users' },
];

export const CAPABILITY_FIELDS_INVALID = 'Fix the context length and max output to save.';

export const ROUTE_EDIT_FIELD_LABELS: Record<string, string> = {
  upstream_provider: 'Provider',
  openrouter_provider: 'OpenRouter provider',
  openrouter_sort: 'OpenRouter sort',
  base_url: 'Base URL',
  deployment_type: 'Deployment',
  api_key_id: 'API key',
  provider_model_id: 'Provider model ID',
  quota_limit: 'Quota limit',
  concurrency_limit: 'Concurrency limit',
};

// Why a control that would drop an unsaved draft is unavailable for now.
export const HELD_FOR_DRAFTS = 'Save or discard the unsaved changes first';

// The gateway's own reason. The shared mapping puts the sign-in pages' text in
// place of some sentences (one that names an invalid token reads "Invalid or
// expired token"), which would hide why a route edit, disable or delete was
// refused.
export function routeErrorMessage(err: unknown) {
  return err instanceof APIError && err.message ? err.message : getErrorMessage(err);
}

/**
 * Whether the gateway asks the administrator to confirm a route write: a save
 * would send the provider's stored keys to a host, port or scheme none of the
 * provider's routes uses, a new model would be open to accounts other than
 * administrators, or a deletion would take a model out of the model catalog.
 */
export function asksForConfirmation(err: unknown) {
  return err instanceof APIError && err.code === 'ADMIN_CONFIRMATION_REQUIRED';
}

export function routeKey(route: Pick<ProviderRoute, 'model_id' | 'route_id'>) {
  return `${route.model_id}\u0000${route.route_id}`;
}

/**
 * `routes` with the model-wide levels of `fresh`'s model taken from `fresh`.
 *
 * A save answers with the one row it changed, but the levels `/v1/models`
 * lists for the model can change with it, and every row of the model carries
 * them. The server computed `fresh`'s after the change, so they hold for all.
 */
export function withModelLevels(routes: ProviderRoute[], fresh: ProviderRoute): ProviderRoute[] {
  return routes.map((route) =>
    route.model_id === fresh.model_id
      ? {
          ...route,
          model_reasoning_efforts_published: fresh.model_reasoning_efforts_published,
          model_reasoning_coverage: fresh.model_reasoning_coverage,
        }
      : route,
  );
}

export function routeWeightKey(route: Pick<RouteWeight, 'model_id' | 'endpoint_id'>) {
  return `${route.model_id}\u0000${route.endpoint_id}`;
}

export function pricingValueValid(value: string) {
  const trimmed = value.trim();
  if (!trimmed) return false;
  const parsed = Number.parseFloat(trimmed);
  return Number.isFinite(parsed) && parsed >= 0;
}

export function optionalPricingValueValid(value: string) {
  return !value.trim() || pricingValueValid(value);
}

export function runtimePricingPayload(
  form: Pick<
    CreateRouteForm,
    'pricingPrompt' | 'pricingCompletion' | 'pricingCacheReads' | 'pricingCacheWrites'
  >,
): Record<string, string> {
  const pricing: Record<string, string> = {
    prompt: form.pricingPrompt.trim(),
    completion: form.pricingCompletion.trim(),
  };
  const cacheReads = form.pricingCacheReads.trim();
  const cacheWrites = form.pricingCacheWrites.trim();
  if (cacheReads) pricing.input_cache_reads = cacheReads;
  if (cacheWrites) pricing.input_cache_writes = cacheWrites;
  return pricing;
}

export function formatWeight(value: number) {
  return Number.isInteger(value) ? String(value) : value.toFixed(3);
}

export function parseWeightDraft(value: string) {
  if (value.trim() === '') {
    return null;
  }
  const parsed = Number(value);
  if (!Number.isFinite(parsed) || parsed < 0) {
    return null;
  }
  return parsed;
}

export function keyLabel(route: ProviderRoute) {
  // A custom provider connected without a key: there is no default key to name.
  if (route.api_key.source === 'none') return 'No key';
  if (route.api_key.source === 'default') return `Configured default ${route.api_key.provider} key`;
  const label = route.api_key.label ? `${route.api_key.label} · ` : '';
  return `${label}${route.api_key.key_prefix ?? route.api_key.source}`;
}

/**
 * The key picker's first choice, which picks no key of its own: the provider's
 * default key, or no key at all for a provider that serves without one.
 */
export function defaultKeyOptionLabel(provider: string, servesWithoutKey: boolean) {
  if (!provider) return 'No provider selected';
  return servesWithoutKey ? 'No key' : `Configured default ${provider} key`;
}

export function noProviderOptionLabel(routeType: ProviderRouteType) {
  if (routeType === 'quota') return 'No quota providers available';
  if (routeType === 'concurrency') return 'No concurrency providers available';
  return 'No providers available';
}

export function noProviderHelpText(routeType: ProviderRouteType) {
  if (routeType === 'quota') {
    return 'This model already has every configured quota provider.';
  }
  if (routeType === 'concurrency') {
    return 'This model already has every configured concurrency provider.';
  }
  return 'There are no configured providers left for this route type.';
}

export function overrideNotApplied(route: ProviderRoute) {
  return route.source === 'override' && route.override_applied === false;
}

/** Why batch work may or may not use a route, for its badge and button. */
export function batchTitle(route: ProviderRoute): string {
  const local = route.batch_allowed_default;
  const where = local ? "one of the gateway's own servers" : "not one of the gateway's own servers";
  if (route.batch_allowed_choice == null) {
    return route.batch_allowed
      ? `Batch work may use it: by default batch requests run only on the gateway's own servers, and this is ${where}.`
      : `Batch work may not use it: by default batch requests run only on the gateway's own servers, and this is ${where}.`;
  }
  return route.batch_allowed
    ? `An administrator allowed batch work on it (by default it would ${local ? '' : 'not '}take batch work: it is ${where}).`
    : `An administrator forbade batch work on it (by default it would ${local ? '' : 'not '}take batch work: it is ${where}).`;
}

export function sourceLabel(route: ProviderRoute) {
  if (overrideNotApplied(route)) return 'Override not applied';
  if (route.source === 'override') return 'Override active';
  if (route.source === 'runtime') return 'Runtime added';
  return 'Config default';
}

export function routeLimitLabel(route: ProviderRoute) {
  if (route.route_type === 'on_demand') return 'Unlimited';
  if (route.quota_limit) return route.quota_limit.toLocaleString();
  if (route.concurrency_limit) return route.concurrency_limit.toLocaleString();
  return '—';
}

export function usesNimbusAdmission(route: ProviderRoute) {
  return route.admission === 'nimbus';
}

export function inactiveRouteTitle(route: ProviderRoute, showsWeight: boolean) {
  if (route.strategy === 'nimbus' && !showsWeight) {
    return 'This route is excluded from routing.';
  }
  return route.disabled
    ? 'Disabled: kept with its weight, but no request, retry, fallback or offload goes to it.'
    : 'Its weight is 0, so routing sends it nothing.';
}

export function canEditConcurrencyLimit(route: ProviderRoute) {
  return (
    !usesNimbusAdmission(route) &&
    route.source === 'runtime' &&
    route.route_type === 'concurrency' &&
    route.upstream_provider === 'openrouter' &&
    Boolean(routeOpenRouterProvider(route))
  );
}

export function formatRouteQuotaValue(value: number | null | undefined) {
  if (value == null || !Number.isFinite(value)) return '—';
  return Math.round(value).toLocaleString();
}

export function routeQuotaCurrentLimit(route: ProviderRoute) {
  return route.quota_current_limit ?? route.quota_limit ?? null;
}

export function routeQuotaUsedPercent(route: ProviderRoute) {
  const limit = routeQuotaCurrentLimit(route);
  if (limit == null || limit <= 0 || route.quota_remaining == null) return null;
  return Math.min(100, Math.max(0, ((limit - route.quota_remaining) / limit) * 100));
}

export function routeQuotaResetLabel(route: ProviderRoute) {
  if (!route.quota_reset_at) return null;
  const resetAt = new Date(route.quota_reset_at);
  if (Number.isNaN(resetAt.getTime())) return null;
  return resetAt.toLocaleTimeString('en-US', {
    hour: '2-digit',
    minute: '2-digit',
    timeZoneName: 'short',
  });
}

export function routeTypeAllowedForStrategy(routeType: ProviderRouteType, isRoutewise: boolean) {
  return routeType === 'on_demand' || isRoutewise;
}

export function routeTypeOptionsForStrategy(isRoutewise: boolean) {
  return ROUTE_TYPE_OPTIONS.filter((option) =>
    routeTypeAllowedForStrategy(option.value, isRoutewise),
  );
}

export function optionFor(providerOptions: ProviderRouteOption[], provider: string) {
  return providerOptions.find((option) => option.provider === provider);
}

export function openRouterProviderFromKind(kind: string) {
  return /^openrouter\[([A-Za-z0-9_.-]+(?:\/[A-Za-z0-9_.-]+)*)\]$/.exec(kind)?.[1] ?? null;
}

export function isOpenRouterOption(option: ProviderRouteOption) {
  return option.kind === 'openrouter' || Boolean(openRouterProviderFromKind(option.kind));
}

export function primaryProviderOptions(providerOptions: ProviderRouteOption[]) {
  const options: ProviderRouteOption[] = [];
  let openRouterOption: ProviderRouteOption | null = null;
  const seen = new Set<string>();

  for (const option of providerOptions) {
    if (isOpenRouterOption(option)) {
      // Pins share OpenRouter's key and its route-type policy, so the first
      // OpenRouter-kind option describes the collapsed target.
      openRouterOption ??= {
        provider: 'openrouter',
        label: 'OpenRouter',
        kind: 'openrouter',
        key_provider: option.key_provider,
        default_base_url: option.default_base_url,
        route_types: option.route_types,
      };
      continue;
    }
    if (seen.has(option.provider)) continue;
    seen.add(option.provider);
    options.push(option);
  }

  if (openRouterOption && !seen.has('openrouter')) {
    options.push(openRouterOption);
  }
  return options;
}

export function openRouterProviderOptionsFor(
  providerOptions: ProviderRouteOption[],
  explicitOptions: OpenRouterProviderOption[] = [],
) {
  const pins = new Map<string, string>();
  for (const option of explicitOptions) {
    if (option.provider) pins.set(option.provider, option.label);
  }
  for (const option of providerOptions) {
    const provider = openRouterProviderFromKind(option.kind);
    if (provider && !pins.has(provider)) {
      pins.set(provider, option.label.replace(/\s+via OpenRouter$/i, ''));
    }
  }
  return [
    OPENROUTER_AUTO_OPTION,
    ...Array.from(pins, ([provider, label]) => ({ provider, label })),
  ];
}

export function optionSupportsRouteType(option: ProviderRouteOption, routeType: ProviderRouteType) {
  // The gateway reports which route types the deployment allows per provider;
  // an option without the field is unrestricted.
  return option.route_types ? option.route_types.includes(routeType) : true;
}

// Mirrors the gateway's endpoint comparison closely enough to tell whether an
// edit still points at the route's current endpoint.
export function canonicalEndpointUrl(value: string) {
  const trimmed = value.trim();
  try {
    const url = new URL(
      trimmed.includes('://') ? trimmed : `https://${trimmed.replace(/^\/+/, '')}`,
    );
    return `${url.protocol}//${url.host}${url.pathname.replace(/\/+$/, '')}`;
  } catch {
    return trimmed.replace(/\/+$/, '');
  }
}

// A draft with no effort rows keeps the route's default map; compare it as that.
export function withDefaultEffortMap(
  draft: RuntimeModelCapabilities | null,
  defaults: RouteCapabilities,
): RuntimeModelCapabilities | null {
  if (!draft || draft.reasoning_effort_map) return draft;
  return { ...draft, reasoning_effort_map: defaults.reasoning_effort_map ?? null };
}

function sameEffortMaps(
  a: Record<string, string> | null | undefined,
  b: Record<string, string> | null | undefined,
) {
  const left = Object.entries(a ?? {});
  const right = Object.entries(b ?? {});
  return (
    left.length === right.length &&
    left.every(([level, value], index) => right[index][0] === level && right[index][1] === value)
  );
}

// The effort map to save with the other values. Different from the route's
// default: the map. Equal to it: none is sent, which keeps the route's current
// setting -- or, when a console map is in use now, null, which returns the
// route to its default instead of keeping that map.
export function effortMapToSend(
  draft: RuntimeModelCapabilities,
  defaults: RouteCapabilities,
  served: RouteCapabilities,
): RuntimeModelCapabilities {
  if (!sameEffortMaps(draft.reasoning_effort_map, defaults.reasoning_effort_map)) return draft;
  const { reasoning_effort_map: _default, ...rest } = draft;
  return sameEffortMaps(served.reasoning_effort_map, defaults.reasoning_effort_map)
    ? rest
    : { ...rest, reasoning_effort_map: null };
}

export function shownRouteValue(value: unknown): string {
  return value === null || value === undefined || value === '' ? '(default)' : String(value);
}

export function ensureOpenRouterProviderOption(
  options: OpenRouterProviderOption[],
  provider: string,
) {
  if (
    !provider ||
    provider === OPENROUTER_PROVIDER_CUSTOM ||
    options.some((option) => option.provider === provider)
  ) {
    return options;
  }
  return [...options, { provider, label: provider }];
}

export function withCustomOpenRouterOption(options: OpenRouterProviderOption[]) {
  return options.some((option) => option.provider === OPENROUTER_PROVIDER_CUSTOM)
    ? options
    : [...options, OPENROUTER_CUSTOM_OPTION];
}

export function openRouterRoutingValue(selectedProvider: string, sort: string) {
  if (selectedProvider) return `${OPENROUTER_ROUTING_PROVIDER_PREFIX}${selectedProvider}`;
  if (sort) return `${OPENROUTER_ROUTING_SORT_PREFIX}${sort}`;
  return OPENROUTER_ROUTING_AUTO;
}

export function openRouterProviderFromRoutingValue(value: string) {
  return value.startsWith(OPENROUTER_ROUTING_PROVIDER_PREFIX)
    ? value.slice(OPENROUTER_ROUTING_PROVIDER_PREFIX.length)
    : OPENROUTER_PROVIDER_AUTO;
}

export function openRouterSortFromRoutingValue(value: string) {
  return value.startsWith(OPENROUTER_ROUTING_SORT_PREFIX)
    ? value.slice(OPENROUTER_ROUTING_SORT_PREFIX.length)
    : '';
}

export function openRouterRoutingOptions(
  options: OpenRouterProviderOption[],
  allowAutomaticRouting = true,
) {
  const providerOptions = options
    .filter((option) => option.provider !== OPENROUTER_PROVIDER_AUTO)
    .map((option) => ({
      value: `${OPENROUTER_ROUTING_PROVIDER_PREFIX}${option.provider}`,
      label:
        option.provider === OPENROUTER_PROVIDER_CUSTOM
          ? 'Custom provider...'
          : `Provider: ${option.label}`,
    }));
  if (!allowAutomaticRouting) return providerOptions;
  return [
    { value: OPENROUTER_ROUTING_AUTO, label: 'Auto' },
    ...OPENROUTER_SORT_ROUTING_OPTIONS,
    ...providerOptions,
  ];
}

/**
 * The OpenRouter routing choices for the selector: OpenRouter's own routing
 * (automatic, or sorted by price, throughput or latency) apart from pinning
 * one provider. Same values; only the presentation is grouped.
 */
export function groupOpenRouterRouting(options: ReadonlyArray<{ value: string; label: string }>) {
  const pinned = options.filter((option) =>
    option.value.startsWith(OPENROUTER_ROUTING_PROVIDER_PREFIX),
  );
  const routing = options.filter(
    (option) => !option.value.startsWith(OPENROUTER_ROUTING_PROVIDER_PREFIX),
  );
  return [
    ...(routing.length ? [{ label: 'Let OpenRouter choose', options: routing }] : []),
    ...(pinned.length ? [{ label: 'Pin a provider', options: pinned }] : []),
  ];
}

export function resolvedOpenRouterProvider(selectedProvider: string, customProvider: string) {
  if (selectedProvider === OPENROUTER_PROVIDER_CUSTOM) {
    const cleaned = customProvider.trim();
    return cleaned || null;
  }
  return selectedProvider || null;
}

export function formSignature(value: unknown) {
  return JSON.stringify(value);
}

export function customOpenRouterProviderValid(selectedProvider: string, customProvider: string) {
  if (selectedProvider !== OPENROUTER_PROVIDER_CUSTOM) return true;
  return OPENROUTER_PROVIDER_SLUG_RE.test(customProvider.trim());
}

export function openRouterSortForPayload(
  upstreamProvider: string,
  selectedOpenRouterProvider: string,
  sort: string,
) {
  if (upstreamProvider !== 'openrouter') return null;
  if (selectedOpenRouterProvider !== OPENROUTER_PROVIDER_AUTO) return null;
  return sort ? (sort as OpenRouterSortPolicy) : null;
}

export function defaultProviderModelIdFor(provider: string, routes: ProviderRoute[]) {
  const matchingRoute = routes.find(
    (route) =>
      routePrimaryUpstreamProvider(route) === provider &&
      typeof route.provider_model_id === 'string' &&
      route.provider_model_id.trim(),
  );
  return matchingRoute?.provider_model_id ?? '';
}

export function openRouterProviderOptionsForCreate(
  allOptions: OpenRouterProviderOption[],
  routeType: ProviderRouteType,
  routes: ProviderRoute[],
) {
  // Whether OpenRouter may carry this route type at all is the provider
  // option's route_types (the deployment's policy), checked by the provider
  // selector; here only the pins already used for the type drop out, and a
  // metered type (quota, concurrency) must name a provider rather than Auto.
  const usedPins = new Set(
    routes
      .filter(
        (route) =>
          route.route_type === routeType && routePrimaryUpstreamProvider(route) === 'openrouter',
      )
      .map(routeOpenRouterProvider),
  );
  return allOptions.filter(
    (option) =>
      !usedPins.has(option.provider) &&
      (routeType === 'on_demand' || option.provider !== OPENROUTER_PROVIDER_AUTO),
  );
}

export function createProviderOptionsFor(
  providerOptions: ProviderRouteOption[],
  routeType: ProviderRouteType,
  routes: ProviderRoute[] = [],
) {
  const usedProviders = new Set(
    routes
      .filter((route) => route.route_type === routeType)
      .map((route) => routePrimaryProvider(route)),
  );
  return providerOptions.filter(
    (option) =>
      optionSupportsRouteType(option, routeType) &&
      (option.provider === 'openrouter' || !usedProviders.has(option.provider)),
  );
}

export function isSwitchableRouteStrategy(value: string): value is SwitchableRouteStrategy {
  return value === 'fixed' || value === 'routewise' || value === 'nimbus';
}

// Why the routing policy of a model on a catalog-set router cannot be changed here.
export function catalogRouterHeld(router: string) {
  return (
    `The model catalog sets the ${router} router. The console can only set Nimbus, fixed or ` +
    `routewise and could not switch the model back to ${router}, so change it in the catalog.`
  );
}

/** Explain how a catalog-managed router selects a route. */
export function catalogRouterNote(router: string, modelId: string) {
  return `The ${router} router, set in the model catalog, decides how ${modelId}'s requests are split, not these weights alone.`;
}
