'use client';

import dynamic from 'next/dynamic';
import Link from 'next/link';
import { useRouter } from 'next/navigation';

import { useMoney } from '@/lib/hooks/useMoney';
import {
  FormEvent,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from 'react';
import { useAccountToast } from '@/lib/hooks/useAccountToast';
import {
  OffloadRoute,
  OpenRouterProviderOption,
  OpenRouterSortPolicy,
  ProviderApiKeyItem,
  ProviderRoute,
  ProviderRouteStrategy,
  ProviderRouteType,
  RouteDeploymentType,
  ProviderRouteOption,
  Role,
  RouteWeight,
  RouteCapabilities,
  type RouteEffortPreview,
  RuntimeModelCapabilities,
  SwitchableRouteStrategy,
  clearRouteWeight,
  createProviderRouteModel,
  createProviderRouteCandidate,
  deleteProviderRoute,
  deleteProviderRouteCandidate,
  listOffloadRoutes,
  listRouteWeights,
  listProviderKeys,
  listOpenRouterProviderOptions,
  listProviderRoutes,
  previewRouteEffortPreset,
  removeProviderRoute,
  restoreProviderRoute,
  setRouteWeight,
  updateProviderRoute,
  updateProviderRouteCandidate,
  updateProviderRouteBatch,
  updateProviderRouteState,
  updateProviderRouteCapabilities,
  resetProviderRouteCapabilities,
  updateProviderRouteStrategy,
  verifyProviderRoute,
  verifyProviderRouteModel,
  verifyProviderRouteCandidate,
} from '@/lib/api/admin';
import type { Change } from '@/components/features/admin/confirm/ChangeList';
import { EditBar } from '@/components/features/admin/confirm/EditBar';
import {
  ReauthPassword,
  useConfirmsWithoutPassword,
} from '@/components/features/admin/confirm/ReauthPassword';
import { useSpendAdminSso } from '@/components/features/admin/confirm/adminSsoReauth';
import { useConfirmAction } from '@/components/features/admin/confirm/useConfirmAction';
import { writeEach } from '@/components/features/admin/confirm/writeEach';
import { ROUTING_MODELS_PATH } from '@/components/features/admin/routingRoutes';
import { APIError, getErrorMessage } from '@/lib/utils/errors';
import { saveNimbusModel, type NimbusInstances } from '@/lib/api/nimbus';
import { DecisionDisclosure } from './DecisionTimeline';
import { NimbusLocalEngines, useNimbusModel } from './NimbusLocalEngines';
import {
  NimbusRemoteSettings,
  remoteDraft,
  readNimbusPolicy,
  type RemoteDraft,
} from './NimbusRemoteSettings';
import { OffloadRoutePanel } from './OffloadRoutePanel';
import { RouteDeploymentField, inferDeploymentType } from './RouteDeploymentField';
import {
  RouteCapabilityFields,
  capabilityChanges,
  capabilityDefaultsLabel,
  capabilityDraftFrom,
  describeCapabilities,
  emptyCapabilityDraft,
  readCapabilityDraft,
  readEffortRows,
  sameCapabilities,
  sameCapabilityDraft,
  sameEffortMap,
  type CapabilityDraft,
  type EffortRow,
  type DeclaredChoice,
} from './RouteCapabilityFields';
import type { OffloadQueueInfo } from './OffloadRoutePanel';
import {
  OPENROUTER_PROVIDER_AUTO,
  openRouterProviderLabel,
  providerLabel,
  routeOpenRouterProvider,
  routePrimaryProvider,
  routePrimaryUpstreamProvider,
  routeTargetLabel,
} from './routeTargetLabel';
import { Select } from '@/components/ui/Select';
import { useLeaveGuard } from './useLeaveGuard';

// The two panels carry the recharts bundle, and most models show neither.
const NimbusDecisionsPanel = dynamic(
  () => import('./NimbusDecisionsPanel').then((m) => m.NimbusDecisionsPanel),
  { ssr: false, loading: () => <DecisionsLoading /> },
);
const RoutewiseDecisionsPanel = dynamic(
  () => import('./RoutewiseDecisionsPanel').then((m) => m.RoutewiseDecisionsPanel),
  { ssr: false, loading: () => <DecisionsLoading /> },
);

function DecisionsLoading() {
  return <div className="h-[280px] animate-pulse rounded-lg bg-gray-50" />;
}

type RouteForm = {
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

type CreateRouteForm = {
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
  contextLength: string;
  maxOutputLength: string;
  imageInput: DeclaredChoice;
  toolCalling: DeclaredChoice;
  otherInputModalities: string[];
  effortRows: EffortRow[];
};

const emptyCreateForm: CreateRouteForm = {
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
  ...emptyCapabilityDraft,
};

const OPENROUTER_PROVIDER_CUSTOM = '__custom__';
const OPENROUTER_ROUTING_AUTO = 'auto';
const OPENROUTER_ROUTING_SORT_PREFIX = 'sort:';
const OPENROUTER_ROUTING_PROVIDER_PREFIX = 'provider:';
const OPENROUTER_AUTO_OPTION: OpenRouterProviderOption = {
  provider: OPENROUTER_PROVIDER_AUTO,
  label: 'Auto',
};
const OPENROUTER_CUSTOM_OPTION: OpenRouterProviderOption = {
  provider: OPENROUTER_PROVIDER_CUSTOM,
  label: 'Custom...',
};
const ROUTE_TYPE_LABELS: Record<ProviderRouteType, string> = {
  on_demand: 'On-demand',
  quota: 'Quota',
  concurrency: 'Concurrency',
};
const ROUTE_TYPE_OPTIONS: Array<{ value: ProviderRouteType; label: string }> = (
  Object.keys(ROUTE_TYPE_LABELS) as ProviderRouteType[]
).map((value) => ({ value, label: ROUTE_TYPE_LABELS[value] }));

const routeTypeLabel = (value: string) => ROUTE_TYPE_LABELS[value as ProviderRouteType] ?? value;

const STRATEGY_LABELS: Record<ProviderRouteStrategy, string> = {
  fixed: 'Fixed',
  routewise: 'RouteWise',
};
const OPENROUTER_PROVIDER_SLUG_RE = /^[A-Za-z0-9_.-]+(?:\/[A-Za-z0-9_.-]+)*$/;
const OPENROUTER_SORT_ROUTING_OPTIONS: Array<{
  value: `${typeof OPENROUTER_ROUTING_SORT_PREFIX}${OpenRouterSortPolicy}`;
  label: string;
}> = [
  { value: 'sort:price', label: 'Sort by price' },
  { value: 'sort:throughput', label: 'Sort by throughput' },
  { value: 'sort:latency', label: 'Sort by latency' },
];
const EMPTY_PROVIDER_ROUTES: ProviderRoute[] = [];
const MODEL_ROLE_OPTIONS: Array<{ value: Role; label: string }> = [
  { value: 'admin', label: 'Admin only' },
  { value: 'internal', label: 'Internal and admins' },
  { value: 'pro', label: 'Pro, internal, and admins' },
  { value: 'free', label: 'All users' },
];

// The gateway's own reason. The shared mapping puts the sign-in pages' text in
// place of some sentences (one that names an invalid token reads "Invalid or
// expired token"), which would hide why a route edit, disable or delete was
// refused.
function routeErrorMessage(err: unknown) {
  return err instanceof APIError && err.message ? err.message : getErrorMessage(err);
}

/**
 * Whether the gateway asks the administrator to confirm a route write: a save
 * would send the provider's stored keys to a host, port or scheme none of the
 * provider's routes uses, a new model would be open to accounts other than
 * administrators, or a deletion would take a model out of the model catalog.
 */
function asksForConfirmation(err: unknown) {
  return err instanceof APIError && err.code === 'ADMIN_CONFIRMATION_REQUIRED';
}

/**
 * What a route save's confirmation says when the save changes more than where
 * the provider's keys go. Without one, it asks about the keys' new address.
 */
interface RouteSavePrompt {
  title: string;
  /** What the save does, in a sentence or two the password request follows. */
  body: ReactNode;
  confirmLabel: string;
  /** Why Confirm did nothing: no password was entered. */
  missingPassword: string;
}

function routeKey(route: Pick<ProviderRoute, 'model_id' | 'route_id'>) {
  return `${route.model_id}\u0000${route.route_id}`;
}

/**
 * `routes` with the model-wide levels of `fresh`'s model taken from `fresh`.
 *
 * A save answers with the one row it changed, but the levels `/v1/models`
 * lists for the model can change with it, and every row of the model carries
 * them. The server computed `fresh`'s after the change, so they hold for all.
 */
function withModelLevels(routes: ProviderRoute[], fresh: ProviderRoute): ProviderRoute[] {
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

function routeWeightKey(route: Pick<RouteWeight, 'model_id' | 'endpoint_id'>) {
  return `${route.model_id}\u0000${route.endpoint_id}`;
}

function pricingValueValid(value: string) {
  const trimmed = value.trim();
  if (!trimmed) return false;
  const parsed = Number.parseFloat(trimmed);
  return Number.isFinite(parsed) && parsed >= 0;
}

function optionalPricingValueValid(value: string) {
  return !value.trim() || pricingValueValid(value);
}

function runtimePricingPayload(form: CreateRouteForm): Record<string, string> {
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

function formatWeight(value: number) {
  return Number.isInteger(value) ? String(value) : value.toFixed(3);
}

function parseWeightDraft(value: string) {
  if (value.trim() === '') {
    return null;
  }
  const parsed = Number(value);
  if (!Number.isFinite(parsed) || parsed < 0) {
    return null;
  }
  return parsed;
}

function keyLabel(route: ProviderRoute) {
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
function defaultKeyOptionLabel(provider: string, servesWithoutKey: boolean) {
  if (!provider) return 'No provider selected';
  return servesWithoutKey ? 'No key' : `Configured default ${provider} key`;
}

function noProviderOptionLabel(routeType: ProviderRouteType) {
  if (routeType === 'quota') return 'No quota providers available';
  if (routeType === 'concurrency') return 'No concurrency providers available';
  return 'No providers available';
}

function noProviderHelpText(routeType: ProviderRouteType) {
  if (routeType === 'quota') {
    return 'This model already has every configured quota provider.';
  }
  if (routeType === 'concurrency') {
    return 'This model already has every configured concurrency provider.';
  }
  return 'There are no configured providers left for this route type.';
}

function overrideNotApplied(route: ProviderRoute) {
  return route.source === 'override' && route.override_applied === false;
}

/** Why batch work may or may not use a route, for its badge and button. */
function batchTitle(route: ProviderRoute): string {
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

function sourceLabel(route: ProviderRoute) {
  if (overrideNotApplied(route) && !route.removed) return 'Override not applied';
  if (route.source === 'override') return 'Override active';
  if (route.source === 'runtime') return 'Runtime added';
  return 'Config default';
}

function routeLimitLabel(route: ProviderRoute) {
  if (route.route_type === 'on_demand') return 'Unlimited';
  if (route.quota_limit) return route.quota_limit.toLocaleString();
  if (route.concurrency_limit) return route.concurrency_limit.toLocaleString();
  return '—';
}

function usesNimbusAdmission(route: ProviderRoute) {
  return route.admission === 'nimbus';
}

function inactiveRouteTitle(route: ProviderRoute, showsWeight: boolean) {
  if (route.strategy === 'nimbus' && !showsWeight) {
    return route.removed
      ? 'This route stays deleted after restarts. Restore returns it with its saved settings and enabled state.'
      : 'This route is excluded from routing.';
  }
  if (route.removed) {
    return 'Deleted from this deployment: it serves nothing and stays deleted after restarts. Restore brings it back with its edits and weight.';
  }
  return route.disabled
    ? 'Disabled: kept with its weight, but no request, retry, fallback or offload goes to it.'
    : 'Its weight is 0, so routing sends it nothing.';
}

function canEditConcurrencyLimit(route: ProviderRoute) {
  return (
    !usesNimbusAdmission(route) &&
    route.source === 'runtime' &&
    route.route_type === 'concurrency' &&
    route.upstream_provider === 'openrouter' &&
    Boolean(routeOpenRouterProvider(route))
  );
}

function formatRouteQuotaValue(value: number | null | undefined) {
  if (value == null || !Number.isFinite(value)) return '—';
  return Math.round(value).toLocaleString();
}

function routeQuotaCurrentLimit(route: ProviderRoute) {
  return route.quota_current_limit ?? route.quota_limit ?? null;
}

function routeQuotaUsedPercent(route: ProviderRoute) {
  const limit = routeQuotaCurrentLimit(route);
  if (limit == null || limit <= 0 || route.quota_remaining == null) return null;
  return Math.min(100, Math.max(0, ((limit - route.quota_remaining) / limit) * 100));
}

function routeQuotaResetLabel(route: ProviderRoute) {
  if (!route.quota_reset_at) return null;
  const resetAt = new Date(route.quota_reset_at);
  if (Number.isNaN(resetAt.getTime())) return null;
  return resetAt.toLocaleTimeString('en-US', {
    hour: '2-digit',
    minute: '2-digit',
    timeZoneName: 'short',
  });
}

function RouteQuotaCell({ route }: { route: ProviderRoute }) {
  const limit = routeQuotaCurrentLimit(route);
  const usedPct = routeQuotaUsedPercent(route);
  const resetLabel = routeQuotaResetLabel(route);
  if (route.quota_remaining == null || limit == null) {
    return (
      <div>
        <div>{routeLimitLabel(route)}</div>
        <div className="mt-1 text-[11px] leading-4 text-gray-500">Snapshot pending</div>
      </div>
    );
  }

  return (
    <div className="space-y-1">
      <div className="tabular-nums text-gray-900">
        {formatRouteQuotaValue(route.quota_remaining)} left
      </div>
      <div className="text-[11px] leading-4 text-gray-500">
        of {formatRouteQuotaValue(limit)} today
      </div>
      {usedPct != null && (
        <div className="h-1 overflow-hidden rounded-full bg-gray-100">
          <div
            className={
              route.quota_remaining === 0
                ? 'h-full bg-red-400'
                : usedPct >= 80
                  ? 'h-full bg-amber-400'
                  : 'h-full bg-emerald-500'
            }
            style={{ width: `${usedPct}%` }}
          />
        </div>
      )}
      {resetLabel && <div className="text-[11px] leading-4 text-gray-500">Resets {resetLabel}</div>}
    </div>
  );
}

function routeTypeAllowedForStrategy(routeType: ProviderRouteType, isRoutewise: boolean) {
  return routeType === 'on_demand' || isRoutewise;
}

function routeTypeOptionsForStrategy(isRoutewise: boolean) {
  return ROUTE_TYPE_OPTIONS.filter((option) =>
    routeTypeAllowedForStrategy(option.value, isRoutewise),
  );
}

function optionFor(providerOptions: ProviderRouteOption[], provider: string) {
  return providerOptions.find((option) => option.provider === provider);
}

function openRouterProviderFromKind(kind: string) {
  return /^openrouter\[([A-Za-z0-9_.-]+(?:\/[A-Za-z0-9_.-]+)*)\]$/.exec(kind)?.[1] ?? null;
}

function isOpenRouterOption(option: ProviderRouteOption) {
  return option.kind === 'openrouter' || Boolean(openRouterProviderFromKind(option.kind));
}

function primaryProviderOptions(providerOptions: ProviderRouteOption[]) {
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

function openRouterProviderOptionsFor(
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

function optionSupportsRouteType(option: ProviderRouteOption, routeType: ProviderRouteType) {
  // The gateway reports which route types the deployment allows per provider;
  // an option without the field is unrestricted.
  return option.route_types ? option.route_types.includes(routeType) : true;
}

// Mirrors the gateway's endpoint comparison closely enough to tell whether an
// edit still points at the route's current endpoint.
function canonicalEndpointUrl(value: string) {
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

// A route edit's capability change: set new values, or return to the defaults.
type CapabilitySave = { capabilities: RuntimeModelCapabilities } | { reset_capabilities: true };

// A draft with no effort rows keeps the route's default map; compare it as that.
function withDefaultEffortMap(
  draft: RuntimeModelCapabilities | null,
  defaults: RouteCapabilities,
): RuntimeModelCapabilities | null {
  if (!draft || draft.reasoning_effort_map) return draft;
  return { ...draft, reasoning_effort_map: defaults.reasoning_effort_map ?? null };
}

// The effort map to save with the other values. Different from the route's
// default: the map. Equal to it: none is sent, which keeps the route's current
// setting -- or, when a console map is in use now, null, which returns the
// route to its default instead of keeping that map.
function effortMapToSend(
  draft: RuntimeModelCapabilities,
  defaults: RouteCapabilities,
  served: RouteCapabilities,
): RuntimeModelCapabilities {
  if (!sameEffortMap(draft.reasoning_effort_map, defaults.reasoning_effort_map)) return draft;
  const { reasoning_effort_map: _default, ...rest } = draft;
  return sameEffortMap(served.reasoning_effort_map, defaults.reasoning_effort_map)
    ? rest
    : { ...rest, reasoning_effort_map: null };
}

const CAPABILITY_FIELDS_INVALID = 'Fix the context length and max output to save.';

const ROUTE_EDIT_FIELD_LABELS: Record<string, string> = {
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

function shownRouteValue(value: unknown): string {
  return value === null || value === undefined || value === '' ? '(default)' : String(value);
}

function ensureOpenRouterProviderOption(options: OpenRouterProviderOption[], provider: string) {
  if (
    !provider ||
    provider === OPENROUTER_PROVIDER_CUSTOM ||
    options.some((option) => option.provider === provider)
  ) {
    return options;
  }
  return [...options, { provider, label: provider }];
}

function withCustomOpenRouterOption(options: OpenRouterProviderOption[]) {
  return options.some((option) => option.provider === OPENROUTER_PROVIDER_CUSTOM)
    ? options
    : [...options, OPENROUTER_CUSTOM_OPTION];
}

function openRouterRoutingValue(selectedProvider: string, sort: string) {
  if (selectedProvider) return `${OPENROUTER_ROUTING_PROVIDER_PREFIX}${selectedProvider}`;
  if (sort) return `${OPENROUTER_ROUTING_SORT_PREFIX}${sort}`;
  return OPENROUTER_ROUTING_AUTO;
}

function openRouterProviderFromRoutingValue(value: string) {
  return value.startsWith(OPENROUTER_ROUTING_PROVIDER_PREFIX)
    ? value.slice(OPENROUTER_ROUTING_PROVIDER_PREFIX.length)
    : OPENROUTER_PROVIDER_AUTO;
}

function openRouterSortFromRoutingValue(value: string) {
  return value.startsWith(OPENROUTER_ROUTING_SORT_PREFIX)
    ? value.slice(OPENROUTER_ROUTING_SORT_PREFIX.length)
    : '';
}

function openRouterRoutingOptions(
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
function groupOpenRouterRouting(options: ReadonlyArray<{ value: string; label: string }>) {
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

function resolvedOpenRouterProvider(selectedProvider: string, customProvider: string) {
  if (selectedProvider === OPENROUTER_PROVIDER_CUSTOM) {
    const cleaned = customProvider.trim();
    return cleaned || null;
  }
  return selectedProvider || null;
}

function formSignature(value: unknown) {
  return JSON.stringify(value);
}

function customOpenRouterProviderValid(selectedProvider: string, customProvider: string) {
  if (selectedProvider !== OPENROUTER_PROVIDER_CUSTOM) return true;
  return OPENROUTER_PROVIDER_SLUG_RE.test(customProvider.trim());
}

function openRouterSortForPayload(
  upstreamProvider: string,
  selectedOpenRouterProvider: string,
  sort: string,
) {
  if (upstreamProvider !== 'openrouter') return null;
  if (selectedOpenRouterProvider !== OPENROUTER_PROVIDER_AUTO) return null;
  return sort ? (sort as OpenRouterSortPolicy) : null;
}

function defaultProviderModelIdFor(provider: string, routes: ProviderRoute[]) {
  const matchingRoute = routes.find(
    (route) =>
      routePrimaryUpstreamProvider(route) === provider &&
      typeof route.provider_model_id === 'string' &&
      route.provider_model_id.trim(),
  );
  return matchingRoute?.provider_model_id ?? '';
}

function openRouterProviderOptionsForCreate(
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

function createProviderOptionsFor(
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

// Why a control that would drop an unsaved draft is unavailable for now.
const HELD_FOR_DRAFTS = 'Save or discard the unsaved changes first';

function isSwitchableRouteStrategy(value: string): value is SwitchableRouteStrategy {
  return value === 'fixed' || value === 'routewise' || value === 'nimbus';
}

// Why the routing policy of a model on a catalog-set router cannot be changed here.
function catalogRouterHeld(router: string) {
  return (
    `The model catalog sets the ${router} router. The console can only set Nimbus, fixed or ` +
    `routewise and could not switch the model back to ${router}, so change it in the catalog.`
  );
}

/** Explain how a catalog-managed router selects a route. */
function catalogRouterNote(router: string, modelId: string) {
  return `The ${router} router, set in the model catalog, decides how ${modelId}'s requests are split, not these weights alone.`;
}

/**
 * Routing → Routes: each model's routes, and everything about one route --
 * its target, its weight and what it accepts. `initialModel` (the page's
 * `?model=`, as a model's card on Models links it) names the model it opens
 * on; without one, or when the gateway lists no such model, it opens on the
 * first.
 */
export function ProviderRoutesTab({ initialModel = '' }: { initialModel?: string } = {}) {
  const router = useRouter();
  const money = useMoney();
  const toast = useAccountToast();
  const [routes, setRoutes] = useState<ProviderRoute[]>([]);
  const [routeWeights, setRouteWeights] = useState<RouteWeight[]>([]);
  const [draftWeights, setDraftWeights] = useState<Record<string, string>>({});
  const [draftConcurrencyLimits, setDraftConcurrencyLimits] = useState<Record<string, string>>({});
  const [savingWeightKey, setSavingWeightKey] = useState<string | null>(null);
  const [providerOptions, setProviderOptions] = useState<ProviderRouteOption[]>([]);
  const [openRouterProviderOptions, setOpenRouterProviderOptions] = useState<
    OpenRouterProviderOption[]
  >([]);
  const [discoveredOpenRouterProviderOptions, setDiscoveredOpenRouterProviderOptions] = useState<
    OpenRouterProviderOption[]
  >([]);
  const [openRouterProvidersLoading, setOpenRouterProvidersLoading] = useState(false);
  const [selectedModel, setSelectedModel] = useState('');
  // The model a link asked for, chosen by the first load that succeeds.
  const requestedModel = useRef(initialModel.trim());
  // One the link asked for that the gateway does not list, said until another is chosen.
  const [unlistedModel, setUnlistedModel] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [editingRoute, setEditingRoute] = useState<ProviderRoute | null>(null);
  // The edited route's capability fields as typed, saved with its other fields.
  const [editCapabilityDraft, setEditCapabilityDraft] =
    useState<CapabilityDraft>(emptyCapabilityDraft);
  // Restore defaults was chosen: saving returns the route to its defaults even
  // where the values set in the console already equal them.
  const [capabilityRestoreChosen, setCapabilityRestoreChosen] = useState(false);
  const [effortRestoreChosen, setEffortRestoreChosen] = useState(false);
  const [effortPreview, setEffortPreview] = useState<{
    key: string;
    preview: RouteEffortPreview | null;
  }>();
  const [addingRoute, setAddingRoute] = useState(false);
  const [creatingModel, setCreatingModel] = useState(false);
  const [createDeploymentTouched, setCreateDeploymentTouched] = useState(false);
  const [newModelId, setNewModelId] = useState('');
  const [newModelStrategy, setNewModelStrategy] = useState<ProviderRouteStrategy>('fixed');
  const [newModelRequiredRole, setNewModelRequiredRole] = useState<Role>('admin');
  const [form, setForm] = useState<RouteForm>({
    upstreamProvider: '',
    openRouterProvider: '',
    customOpenRouterProvider: '',
    openRouterSort: '',
    baseUrl: '',
    deploymentType: null,
    apiKeyId: '',
    providerModelId: '',
    quotaLimit: '',
    concurrencyLimit: '',
  });
  const [createForm, setCreateForm] = useState<CreateRouteForm>(emptyCreateForm);
  const [keyOptions, setKeyOptions] = useState<ProviderApiKeyItem[]>([]);
  const [createKeyOptions, setCreateKeyOptions] = useState<ProviderApiKeyItem[]>([]);
  const [keysLoading, setKeysLoading] = useState(false);
  const [createKeysLoading, setCreateKeysLoading] = useState(false);
  const confirmation = useConfirmAction();
  // A save that sends a provider's keys to a new host is confirmed in a
  // dialog; the password typed there, if any.
  const savePassword = useRef('');
  // Deleting a catalog model's last route takes the model out of the model
  // catalog, which is confirmed in the delete dialog: the password typed there.
  const deletePassword = useRef('');
  // Models whose route the gateway asked to confirm deleting although the
  // console did not take it for a catalog model's last: asked for next time.
  const catalogRemovalAsked = useRef(new Set<string>());
  const confirmsWithoutPassword = useConfirmsWithoutPassword();
  const spendSso = useSpendAdminSso();
  // Fixed weights, the routing policy and a concurrency limit are edited in
  // place; Save writes their drafts.
  const [weightsError, setWeightsError] = useState<string | null>(null);
  const nimbus = useNimbusModel(selectedModel);
  const [cloudDraft, setCloudDraft] = useState<RemoteDraft | null>(null);
  const [editingEngine, setEditingEngine] = useState(false);
  const [draftStrategy, setDraftStrategy] = useState<SwitchableRouteStrategy | null>(null);
  const [strategyError, setStrategyError] = useState<string | null>(null);
  // Route key → why that row's concurrency limit could not be saved.
  const [concurrencyErrors, setConcurrencyErrors] = useState<Record<string, string>>({});
  const [routeEditError, setRouteEditError] = useState<string | null>(null);
  // Why a create failed, shown in its dialog with the values kept.
  const [createError, setCreateError] = useState<string | null>(null);
  const [verifyingKey, setVerifyingKey] = useState<string | null>(null);
  const [verifyingCreateRoute, setVerifyingCreateRoute] = useState(false);
  const [verifiedEditSignature, setVerifiedEditSignature] = useState<string | null>(null);
  const [verifiedCreateSignature, setVerifiedCreateSignature] = useState<string | null>(null);
  const [resettingKey, setResettingKey] = useState<string | null>(null);
  const [deletingKey, setDeletingKey] = useState<string | null>(null);
  const [togglingKey, setTogglingKey] = useState<string | null>(null);
  // The route whose batch choice is being saved.
  const [batchKey, setBatchKey] = useState<string | null>(null);
  const [offloadRoutes, setOffloadRoutes] = useState<OffloadRoute[]>([]);
  const [offloadQueue, setOffloadQueue] = useState<OffloadQueueInfo | null>(null);
  const [offloadLoadError, setOffloadLoadError] = useState<string | null>(null);

  // Loaded on its own so a failure here costs the offload panel, not the whole
  // routes table. Refreshed after the edits that can change whether a stored
  // offload route is in force: a routing-policy switch and a weight change.
  const loadOffloadRoutes = useCallback(async () => {
    try {
      const resp = await listOffloadRoutes();
      setOffloadRoutes(resp.offload_routes);
      setOffloadQueue({ enabled: resp.queue_enabled, maxWaitSeconds: resp.max_wait_seconds });
      setOffloadLoadError(null);
    } catch (err) {
      setOffloadLoadError(routeErrorMessage(err));
    }
  }, []);

  const onOffloadChange = useCallback((modelId: string, offload: OffloadRoute | null) => {
    setOffloadRoutes((current) => {
      const others = current.filter((item) => item.model_id !== modelId);
      return offload ? [...others, offload] : others;
    });
  }, []);

  const loadRoutes = useCallback(async () => {
    setLoading(true);
    try {
      const [resp, loadedWeights] = await Promise.all([listProviderRoutes(), listRouteWeights()]);
      setRoutes(resp.routes);
      setRouteWeights(loadedWeights);
      setProviderOptions(resp.provider_options);
      setOpenRouterProviderOptions(resp.openrouter_provider_options ?? []);
      const models = Array.from(new Set(resp.routes.map((route) => route.model_id))).sort();
      const requested = requestedModel.current;
      requestedModel.current = '';
      const listed = Boolean(requested) && models.includes(requested);
      if (requested && !listed) setUnlistedModel(requested);
      setSelectedModel((current) => current || (listed ? requested : models[0]) || '');
    } catch (err) {
      toast.error(`Failed to load provider routes: ${routeErrorMessage(err)}`);
    } finally {
      setLoading(false);
    }
  }, [toast]);

  useEffect(() => {
    void loadRoutes();
    void loadOffloadRoutes();
  }, [loadOffloadRoutes, loadRoutes]);

  const models = useMemo(
    () => Array.from(new Set(routes.map((route) => route.model_id))).sort(),
    [routes],
  );
  // Dynamic Nimbus routes are managed as engine rows, even when inactive.
  // Hide their active routing projection from generic route actions.
  const selectedRoutes = useMemo(
    () =>
      routes.filter(
        (route) =>
          route.model_id === selectedModel &&
          !nimbus.data?.model.engines.some((engine) => engine.route_id === route.route_id),
      ),
    [routes, selectedModel, nimbus.data?.model.engines],
  );
  const selectedQuotaRoutes = useMemo(
    () =>
      selectedRoutes.filter((route) => route.route_type === 'quota' && !usesNimbusAdmission(route)),
    [selectedRoutes],
  );
  const selectedOffload = useMemo(
    () => offloadRoutes.find((item) => item.model_id === selectedModel) ?? null,
    [offloadRoutes, selectedModel],
  );
  const createFormOpen = addingRoute || creatingModel;
  const createTargetRoutes = creatingModel ? EMPTY_PROVIDER_ROUTES : selectedRoutes;
  const newModelIdValue = newModelId.trim();
  const newModelIdAvailable = !newModelIdValue || !models.includes(newModelIdValue);
  const routeWeightByKey = useMemo(() => {
    const byKey = new Map<string, RouteWeight>();
    for (const routeWeight of routeWeights) {
      byKey.set(routeWeightKey(routeWeight), routeWeight);
    }
    return byKey;
  }, [routeWeights]);
  const providerSelectBaseOptions = useMemo(
    () => primaryProviderOptions(providerOptions),
    [providerOptions],
  );
  const openRouterSelectOptions = useMemo(
    () =>
      openRouterProviderOptionsFor(
        providerOptions,
        discoveredOpenRouterProviderOptions.length > 0
          ? discoveredOpenRouterProviderOptions
          : openRouterProviderOptions,
      ),
    [discoveredOpenRouterProviderOptions, openRouterProviderOptions, providerOptions],
  );
  const editOpenRouterSelectOptions = useMemo(
    () =>
      withCustomOpenRouterOption(
        ensureOpenRouterProviderOption(openRouterSelectOptions, form.openRouterProvider),
      ),
    [form.openRouterProvider, openRouterSelectOptions],
  );
  const selectedOpenRouterProvider = resolvedOpenRouterProvider(
    form.openRouterProvider,
    form.customOpenRouterProvider,
  );
  const selectedCreateOpenRouterProvider = resolvedOpenRouterProvider(
    createForm.openRouterProvider,
    createForm.customOpenRouterProvider,
  );
  const activeOpenRouterProviderModelId =
    createFormOpen && createForm.upstreamProvider === 'openrouter'
      ? createForm.providerModelId.trim()
      : editingRoute && form.upstreamProvider === 'openrouter'
        ? form.providerModelId.trim()
        : '';
  const editEffortTargetChanged = Boolean(
    editingRoute &&
    (routePrimaryUpstreamProvider(editingRoute) !== form.upstreamProvider ||
      (form.upstreamProvider === 'openrouter' &&
        selectedOpenRouterProvider !==
          resolvedOpenRouterProvider(routeOpenRouterProvider(editingRoute), '')) ||
      canonicalEndpointUrl(editingRoute.base_url) !== canonicalEndpointUrl(form.baseUrl) ||
      (editingRoute.provider_model_id ?? '') !== form.providerModelId.trim()),
  );
  const previewForm = createFormOpen ? createForm : editEffortTargetChanged ? form : null;
  const effortProvider = previewForm?.upstreamProvider ?? '';
  const effortModel = previewForm?.providerModelId.trim() ?? '';
  const effortUrl = previewForm?.baseUrl.trim() ?? '';
  const effortPin =
    effortProvider === 'openrouter'
      ? createFormOpen
        ? selectedCreateOpenRouterProvider
        : selectedOpenRouterProvider
      : null;
  const effortRoutePath =
    !createFormOpen && editingRoute && editEffortTargetChanged
      ? `${editingRoute.model_id}/${editingRoute.route_id}`
      : null;
  const effortPreviewKey = JSON.stringify([
    effortProvider,
    effortModel,
    effortUrl,
    effortPin,
    effortRoutePath,
  ]);
  const selectedEffort = effortPreview?.key === effortPreviewKey ? effortPreview.preview : null;
  const selectedEffortPreset = selectedEffort && 'label' in selectedEffort ? selectedEffort : null;
  const selectedLegacyEffort =
    selectedEffort && 'reasoning_efforts_published' in selectedEffort ? selectedEffort : null;
  // The scoped snapshot can be newer than the route list, particularly when
  // another administrator changes policy while a process is being polled.
  const dynamicEngineCount = nimbus.data?.model.engines.length ?? 0;
  const strategy = nimbus.data?.strategy ?? selectedRoutes[0]?.strategy ?? 'fixed';
  const isRoutewise = strategy === 'routewise';
  const isFixed = strategy === 'fixed';
  const isNimbus = strategy === 'nimbus';
  const configuringNimbus = (draftStrategy ?? strategy) === 'nimbus';
  const cloud = cloudDraft ?? (nimbus.data ? remoteDraft(nimbus.data) : null);
  const nimbusUsesRoutewise =
    isNimbus &&
    (nimbus.data?.model.remote_strategy ?? selectedRoutes[0]?.remote_strategy) === 'routewise';
  const usesRoutewise = isRoutewise || nimbusUsesRoutewise;
  const nimbusLocalRoutes = useMemo(
    () => selectedRoutes.filter(usesNimbusAdmission),
    [selectedRoutes],
  );
  const nimbusRemoteRoutes = useMemo(
    () => selectedRoutes.filter((route) => !usesNimbusAdmission(route)),
    [selectedRoutes],
  );
  const showNimbus =
    isNimbus ||
    configuringNimbus ||
    editingEngine ||
    dynamicEngineCount > 0 ||
    nimbusLocalRoutes.length > 0 ||
    !!nimbus.data?.instances.length;
  const nimbusShowLocalWeights = useMemo(
    () =>
      isNimbus &&
      (nimbusLocalRoutes.length + dynamicEngineCount > 1 ||
        nimbusLocalRoutes.some((route) => {
          const rw = routeWeightByKey.get(
            routeWeightKey({ model_id: route.model_id, endpoint_id: route.endpoint_id }),
          );
          return (
            (rw?.effective_weight ?? route.effective_weight) !== 1 || rw?.override_weight != null
          );
        })),
    [isNimbus, nimbusLocalRoutes, dynamicEngineCount, routeWeightByKey],
  );
  const gridColumns =
    'lg:grid-cols-[minmax(0,1.3fr)_minmax(0,1.4fr)_minmax(0,.9fr)_minmax(120px,.6fr)_minmax(80px,.5fr)_264px]';
  const nimbusLocalGridColumns = nimbusShowLocalWeights
    ? 'lg:grid-cols-[minmax(0,1.6fr)_minmax(0,.95fr)_minmax(176px,.9fr)_minmax(86px,.6fr)_minmax(120px,.7fr)]'
    : 'lg:grid-cols-[minmax(0,1.9fr)_minmax(0,1fr)_minmax(96px,.6fr)_minmax(120px,.7fr)]';
  const catalogRouter = isSwitchableRouteStrategy(strategy) ? null : strategy;
  // Only fixed routing uses offload routes (RouteWise and a catalog router such
  // as Nimbus do not), and the console refuses to switch a model that has one; a
  // fixed model needs a second route to offload to. The panel still appears
  // whenever a policy is stored (a model's registry `router:` changed, or the
  // other route went), so the leftover can be seen and cleared, and when the
  // policies failed to load, to say so.
  const showOffloadPanel =
    Boolean(selectedModel) &&
    selectedRoutes.length > 0 &&
    (selectedOffload !== null ||
      (isFixed && (selectedRoutes.length > 1 || offloadLoadError !== null)));
  const createIsRoutewise = creatingModel ? newModelStrategy === 'routewise' : usesRoutewise;
  const createRouteTypeOptions = useMemo(
    () => routeTypeOptionsForStrategy(createIsRoutewise),
    [createIsRoutewise],
  );
  // RouteWise reads no weights, and a new model's only route takes every
  // request whatever its weight: a weight matters only beside other routes.
  const showCreateWeight = !createIsRoutewise && !creatingModel;
  const showCreateLimits =
    createForm.routeType === 'quota' || createForm.routeType === 'concurrency' || showCreateWeight;
  const editingRuntimeRoute = editingRoute?.source === 'runtime';
  // A live strategy switch does not release the catalog's engine and socket binding.
  const editingLeaseRoute = editingRoute?.admission === 'nimbus';
  // A runtime quota route owns its local quota; a config route gets one only
  // while an override provider serves it.
  const editsLocalQuota =
    editingRoute?.route_type === 'quota' &&
    (editingRuntimeRoute ||
      form.upstreamProvider !== routePrimaryProvider(editingRoute) ||
      (form.upstreamProvider === 'openrouter' &&
        (selectedOpenRouterProvider ?? OPENROUTER_PROVIDER_AUTO) !==
          routeOpenRouterProvider(editingRoute)));
  const parsedQuotaLimit = editsLocalQuota ? Number.parseInt(form.quotaLimit, 10) : null;
  const quotaLimitValid =
    !editsLocalQuota ||
    (parsedQuotaLimit !== null && Number.isInteger(parsedQuotaLimit) && parsedQuotaLimit > 0);
  const editsConcurrencyLimit = editingRoute?.route_type === 'concurrency';
  const parsedConcurrencyLimit = editsConcurrencyLimit
    ? Number.parseInt(form.concurrencyLimit, 10)
    : null;
  const concurrencyLimitValid =
    !editsConcurrencyLimit ||
    (parsedConcurrencyLimit !== null &&
      Number.isInteger(parsedConcurrencyLimit) &&
      parsedConcurrencyLimit > 0);
  const parsedCreateQuotaLimit =
    createForm.routeType === 'quota' ? Number.parseInt(createForm.quotaLimit, 10) : null;
  const parsedCreateConcurrencyLimit =
    createForm.routeType === 'concurrency'
      ? Number.parseInt(createForm.concurrencyLimit, 10)
      : null;
  const parsedCreateWeight = Number.parseFloat(createForm.weight);
  const createPricingValid =
    !creatingModel ||
    (pricingValueValid(createForm.pricingPrompt) &&
      pricingValueValid(createForm.pricingCompletion) &&
      optionalPricingValueValid(createForm.pricingCacheReads) &&
      optionalPricingValueValid(createForm.pricingCacheWrites));
  const createCapabilityReading = readCapabilityDraft(createForm);
  const runtimeCapabilities = createCapabilityReading.payload;
  // A new model and an added route both declare their own.
  const createCapabilitiesValid = runtimeCapabilities !== null;
  const createQuotaValid =
    createForm.routeType !== 'quota' ||
    (parsedCreateQuotaLimit !== null &&
      Number.isInteger(parsedCreateQuotaLimit) &&
      parsedCreateQuotaLimit > 0);
  const createConcurrencyValid =
    createForm.routeType !== 'concurrency' ||
    (parsedCreateConcurrencyLimit !== null &&
      Number.isInteger(parsedCreateConcurrencyLimit) &&
      parsedCreateConcurrencyLimit > 0);
  const createWeightValid =
    !showCreateWeight || (Number.isFinite(parsedCreateWeight) && parsedCreateWeight > 0);
  const createRouteTypeValid = routeTypeAllowedForStrategy(createForm.routeType, createIsRoutewise);
  const formOpenRouterProviderValid = customOpenRouterProviderValid(
    form.openRouterProvider,
    form.customOpenRouterProvider,
  );
  const createOpenRouterProviderValid = customOpenRouterProviderValid(
    createForm.openRouterProvider,
    createForm.customOpenRouterProvider,
  );
  const createFormValid =
    (creatingModel ? Boolean(newModelIdValue) && newModelIdAvailable : Boolean(selectedModel)) &&
    Boolean(createForm.upstreamProvider) &&
    Boolean(createForm.baseUrl.trim()) &&
    Boolean(createForm.providerModelId.trim()) &&
    createOpenRouterProviderValid &&
    createRouteTypeValid &&
    createQuotaValid &&
    createConcurrencyValid &&
    createWeightValid &&
    createPricingValid &&
    createCapabilitiesValid;
  const editFormValid =
    Boolean(editingRoute) &&
    Boolean(form.upstreamProvider) &&
    Boolean(form.baseUrl.trim()) &&
    Boolean(form.providerModelId.trim()) &&
    formOpenRouterProviderValid &&
    quotaLimitValid &&
    concurrencyLimitValid;
  const editDeploymentType: RouteDeploymentType =
    form.deploymentType ??
    (editingRoute &&
    form.upstreamProvider === routePrimaryUpstreamProvider(editingRoute) &&
    (form.upstreamProvider !== 'openrouter' ||
      selectedOpenRouterProvider ===
        resolvedOpenRouterProvider(routeOpenRouterProvider(editingRoute), '')) &&
    canonicalEndpointUrl(form.baseUrl) === canonicalEndpointUrl(editingRoute.base_url)
      ? (editingRoute.deployment_type ?? inferDeploymentType(editingRoute.base_url))
      : inferDeploymentType(form.baseUrl));
  const editRoutePayload = useMemo(() => {
    if (!editingRoute) {
      return null;
    }
    return {
      upstream_provider: form.upstreamProvider,
      openrouter_provider:
        form.upstreamProvider === 'openrouter' ? selectedOpenRouterProvider : null,
      openrouter_sort: openRouterSortForPayload(
        form.upstreamProvider,
        form.openRouterProvider,
        form.openRouterSort,
      ),
      base_url: form.baseUrl.trim(),
      ...(form.deploymentType ? { deployment_type: form.deploymentType } : {}),
      api_key_id: form.apiKeyId || null,
      provider_model_id: form.providerModelId.trim(),
      quota_limit: editsLocalQuota ? parsedQuotaLimit : null,
      concurrency_limit: editsConcurrencyLimit ? parsedConcurrencyLimit : null,
    };
  }, [
    editsConcurrencyLimit,
    editingRoute,
    editsLocalQuota,
    form.apiKeyId,
    form.baseUrl,
    form.deploymentType,
    form.openRouterProvider,
    form.openRouterSort,
    form.providerModelId,
    form.upstreamProvider,
    parsedConcurrencyLimit,
    parsedQuotaLimit,
    selectedOpenRouterProvider,
  ]);
  const runtimePricing = runtimePricingPayload(createForm);
  const createRoutePayload = useMemo(
    () => ({
      route_type: createForm.routeType,
      upstream_provider: createForm.upstreamProvider,
      openrouter_provider:
        createForm.upstreamProvider === 'openrouter' ? selectedCreateOpenRouterProvider : null,
      openrouter_sort: openRouterSortForPayload(
        createForm.upstreamProvider,
        createForm.openRouterProvider,
        createForm.openRouterSort,
      ),
      base_url: createForm.baseUrl.trim(),
      deployment_type: createForm.deploymentType,
      api_key_id: createForm.apiKeyId || null,
      provider_model_id: createForm.providerModelId.trim(),
      quota_limit: createForm.routeType === 'quota' ? parsedCreateQuotaLimit : null,
      concurrency_limit:
        createForm.routeType === 'concurrency' ? parsedCreateConcurrencyLimit : null,
      weight: showCreateWeight ? parsedCreateWeight : 1,
    }),
    [
      createForm.apiKeyId,
      createForm.baseUrl,
      createForm.deploymentType,
      createForm.openRouterProvider,
      createForm.openRouterSort,
      createForm.providerModelId,
      createForm.routeType,
      createForm.upstreamProvider,
      parsedCreateConcurrencyLimit,
      parsedCreateQuotaLimit,
      parsedCreateWeight,
      selectedCreateOpenRouterProvider,
      showCreateWeight,
    ],
  );
  const editVerificationSignature = (() => {
    if (!editingRoute || !editRoutePayload) {
      return null;
    }
    return formSignature({
      model_id: editingRoute.model_id,
      route_id: editingRoute.route_id,
      payload: editRoutePayload,
    });
  })();
  const createVerificationSignature = formSignature({
    model_id: creatingModel ? newModelIdValue : selectedModel,
    strategy: creatingModel ? newModelStrategy : strategy,
    required_role: creatingModel ? newModelRequiredRole : undefined,
    prices: creatingModel ? runtimePricing : undefined,
    currency: money.currency,
    capabilities: runtimeCapabilities,
    payload: createRoutePayload,
  });
  const editRouteVerified =
    Boolean(editVerificationSignature) && verifiedEditSignature === editVerificationSignature;
  const createRouteVerified = verifiedCreateSignature === createVerificationSignature;

  // The fields an Apply would change, `old → new`. A limit this edit does not
  // own is sent as null ("leave it"), so it is never listed as a change.
  const routeEditChanges: Change[] = (() => {
    if (!editingRoute || !editRoutePayload) return [];
    const current: Record<string, unknown> = {
      ...editingRoute,
      upstream_provider: routePrimaryUpstreamProvider(editingRoute),
      openrouter_provider: routeOpenRouterProvider(editingRoute) || null,
    };
    const apiKeyLabel = (id: unknown) => {
      const option = keyOptions.find((candidate) => candidate.id === id);
      return option ? (option.label ?? option.key_prefix) : id;
    };
    return Object.entries(editRoutePayload)
      .filter(([field]) => field !== 'quota_limit' || editsLocalQuota)
      .filter(([field]) => field !== 'concurrency_limit' || editsConcurrencyLimit)
      .filter(([field, value]) => shownRouteValue(current[field]) !== shownRouteValue(value))
      .map(([field, value]) => ({
        label: ROUTE_EDIT_FIELD_LABELS[field] ?? field,
        before: shownRouteValue(
          field === 'api_key_id' ? apiKeyLabel(current[field]) : current[field],
        ),
        after: shownRouteValue(field === 'api_key_id' ? apiKeyLabel(value) : value),
      }));
  })();

  // The capability fields, saved by the same Save. Only what the admin changes
  // counts: the values the route serves are kept and not sent, even ones this
  // form would refuse (the catalog does not check them). Values equal to the
  // route's defaults clear the ones set in the console, so the route goes on
  // following its defaults rather than holding a copy of them.
  const editCapabilityReading = readCapabilityDraft(editCapabilityDraft);
  const editCapabilities = editingRoute?.capabilities;
  const liveCapabilityDefaults = editingRoute?.capabilities_baseline ?? editCapabilities;
  const hasConfiguredEffortDefault = Boolean(
    liveCapabilityDefaults?.reasoning_effort_map && !editingRoute?.reasoning_effort_preset_label,
  );
  const editCapabilityDefaults =
    liveCapabilityDefaults && editEffortTargetChanged && !hasConfiguredEffortDefault
      ? {
          ...liveCapabilityDefaults,
          reasoning_effort_map: selectedEffortPreset?.reasoning_effort_map ?? null,
        }
      : liveCapabilityDefaults;
  const editEffortMap = readEffortRows(editCapabilityDraft.effortRows).map;
  const draftFromServedCapabilities = editCapabilities
    ? capabilityDraftFrom({
        ...editCapabilities,
        reasoning_effort_map:
          editingRoute?.reasoning_effort_source === 'preset'
            ? null
            : editCapabilities.reasoning_effort_map,
      })
    : emptyCapabilityDraft;
  const editCapabilitiesOverridden = Boolean(editingRoute?.capabilities_overridden);
  const editCapabilitiesEdited =
    editCapabilities !== undefined &&
    (!sameCapabilityDraft(editCapabilityDraft, draftFromServedCapabilities) ||
      (capabilityRestoreChosen && editCapabilitiesOverridden) ||
      effortRestoreChosen);
  // The defaults as Restore defaults puts them, whether or not the form accepts them.
  const editCapabilityDraftIsDefaults =
    editCapabilityDefaults !== undefined &&
    sameCapabilityDraft(editCapabilityDraft, capabilityDraftFrom(editCapabilityDefaults));
  const editCapabilitySave: CapabilitySave | null = (() => {
    if (!editCapabilities || !editCapabilityDefaults || !editCapabilitiesEdited) return null;
    const draft = withDefaultEffortMap(editCapabilityReading.payload, editCapabilityDefaults);
    if (
      editCapabilitiesOverridden &&
      (editCapabilityDraftIsDefaults || (draft && sameCapabilities(draft, editCapabilityDefaults)))
    ) {
      return draft &&
        sameCapabilities(draft, editCapabilities) &&
        !capabilityRestoreChosen &&
        !effortRestoreChosen
        ? null
        : { reset_capabilities: true };
    }
    if (!draft) return null;
    if (effortRestoreChosen) {
      return { capabilities: { ...draft, reasoning_effort_map: null } };
    }
    return sameCapabilities(draft, editCapabilities)
      ? null
      : { capabilities: effortMapToSend(draft, editCapabilityDefaults, editCapabilities) };
  })();
  const capabilityEditChanges: Change[] = (() => {
    if (!editingRoute || !editCapabilitySave || !editCapabilities || !editCapabilityDefaults) {
      return [];
    }
    const changes = capabilityChanges(
      editCapabilities,
      'capabilities' in editCapabilitySave
        ? {
            ...editCapabilitySave.capabilities,
            reasoning_effort_map:
              editCapabilitySave.capabilities.reasoning_effort_map ??
              editCapabilityDefaults.reasoning_effort_map,
          }
        : editCapabilityDefaults,
    );
    // Values set in the console that equal the defaults: only their source changes.
    if (!changes.length && effortRestoreChosen) {
      return [
        { label: 'Reasoning effort', before: 'Custom mapping', after: 'Use default settings' },
      ];
    }
    return changes.length > 0 || 'capabilities' in editCapabilitySave
      ? changes
      : [
          {
            label: 'Capabilities',
            before: 'Set in the console',
            after: capabilityDefaultsLabel(editingRoute),
          },
        ];
  })();
  // Edited values the form refuses block Save; served ones it would refuse do not.
  const editCapabilitiesInvalid =
    editCapabilitiesEdited && !editCapabilityReading.payload && !editCapabilitySave;
  const editCapabilityShownReading = editCapabilitiesInvalid
    ? editCapabilityReading
    : {
        ...editCapabilityReading,
        contextLengthError: null,
        maxOutputLengthError: null,
        effortMapError: null,
      };
  const editChangeCount = routeEditChanges.length + capabilityEditChanges.length;

  const restoreCapabilityDefaults = () => {
    if (!editCapabilityDefaults) return;
    setEditCapabilityDraft(
      capabilityDraftFrom({
        ...editCapabilityDefaults,
        reasoning_effort_map: editingRoute?.reasoning_effort_preset_label
          ? null
          : editCapabilityDefaults.reasoning_effort_map,
      }),
    );
    setEffortRestoreChosen(false);
    setCapabilityRestoreChosen(true);
  };

  useEffect(() => {
    setEffortRestoreChosen(false);
    if (!editingRoute) {
      setForm({
        upstreamProvider: '',
        openRouterProvider: '',
        customOpenRouterProvider: '',
        openRouterSort: '',
        baseUrl: '',
        deploymentType: null,
        apiKeyId: '',
        providerModelId: '',
        quotaLimit: '',
        concurrencyLimit: '',
      });
      setEditCapabilityDraft(emptyCapabilityDraft);
      setCapabilityRestoreChosen(false);
      setKeyOptions([]);
      return;
    }
    setEditCapabilityDraft(
      editingRoute.capabilities
        ? capabilityDraftFrom({
            ...editingRoute.capabilities,
            reasoning_effort_map:
              editingRoute.reasoning_effort_source === 'preset'
                ? null
                : editingRoute.capabilities.reasoning_effort_map,
          })
        : emptyCapabilityDraft,
    );
    setCapabilityRestoreChosen(false);
    setForm({
      upstreamProvider: routePrimaryUpstreamProvider(editingRoute),
      openRouterProvider: routeOpenRouterProvider(editingRoute),
      customOpenRouterProvider: '',
      openRouterSort: editingRoute.openrouter_sort ?? '',
      baseUrl: editingRoute.base_url,
      deploymentType: null,
      apiKeyId: editingRoute.api_key_id ?? '',
      providerModelId: editingRoute.provider_model_id ?? '',
      quotaLimit: editingRoute.quota_limit ? String(editingRoute.quota_limit) : '',
      concurrencyLimit: editingRoute.concurrency_limit
        ? String(editingRoute.concurrency_limit)
        : '',
    });
  }, [editingRoute]);

  const keyProvider = useMemo(() => {
    const provider = optionFor(providerSelectBaseOptions, form.upstreamProvider);
    return provider?.key_provider ?? form.upstreamProvider;
  }, [form.upstreamProvider, providerSelectBaseOptions]);

  const createKeyProvider = useMemo(() => {
    const provider = optionFor(providerSelectBaseOptions, createForm.upstreamProvider);
    return provider?.key_provider ?? createForm.upstreamProvider;
  }, [createForm.upstreamProvider, providerSelectBaseOptions]);

  // Whether the provider chosen serves without a key: a custom provider
  // connected without one, even one with no route yet. A route that picks no
  // key of its own then sends none.
  const servesWithoutKey =
    optionFor(providerSelectBaseOptions, form.upstreamProvider)?.serves_without_key === true;
  const createServesWithoutKey =
    optionFor(providerSelectBaseOptions, createForm.upstreamProvider)?.serves_without_key === true;

  const createOpenRouterProviderOptions = useMemo(
    () =>
      openRouterProviderOptionsForCreate(
        openRouterSelectOptions,
        createForm.routeType,
        createTargetRoutes,
      ),
    [createForm.routeType, openRouterSelectOptions, createTargetRoutes],
  );
  const createOpenRouterSelectOptions = useMemo(
    () => withCustomOpenRouterOption(createOpenRouterProviderOptions),
    [createOpenRouterProviderOptions],
  );
  const createOpenRouterRoutingOptions = useMemo(
    () =>
      openRouterRoutingOptions(createOpenRouterSelectOptions, createForm.routeType === 'on_demand'),
    [createForm.routeType, createOpenRouterSelectOptions],
  );
  const editOpenRouterRoutingOptions = useMemo(
    () =>
      openRouterRoutingOptions(
        editOpenRouterSelectOptions,
        editingRoute?.route_type === 'on_demand',
      ),
    [editingRoute?.route_type, editOpenRouterSelectOptions],
  );

  const createProviderOptions = useMemo(
    () =>
      createProviderOptionsFor(providerSelectBaseOptions, createForm.routeType, createTargetRoutes),
    [createForm.routeType, providerSelectBaseOptions, createTargetRoutes],
  );

  useEffect(() => {
    if (!createFormOpen || createRouteTypeValid) return;
    const routeType: ProviderRouteType = 'on_demand';
    const nextOpenRouterOptions = openRouterProviderOptionsForCreate(
      openRouterSelectOptions,
      routeType,
      createTargetRoutes,
    );
    const nextProvider = createProviderOptionsFor(
      providerSelectBaseOptions,
      routeType,
      createTargetRoutes,
    )[0];
    setCreateForm((current) => ({
      ...current,
      routeType,
      upstreamProvider: nextProvider?.provider ?? '',
      openRouterProvider:
        nextProvider?.provider === 'openrouter'
          ? (nextOpenRouterOptions[0]?.provider ?? OPENROUTER_PROVIDER_CUSTOM)
          : OPENROUTER_PROVIDER_AUTO,
      customOpenRouterProvider: '',
      openRouterSort: '',
      baseUrl: nextProvider?.default_base_url ?? '',
      apiKeyId: '',
      providerModelId: nextProvider
        ? defaultProviderModelIdFor(nextProvider.provider, createTargetRoutes)
        : '',
    }));
    setVerifiedCreateSignature(null);
  }, [
    createFormOpen,
    createRouteTypeValid,
    createTargetRoutes,
    openRouterSelectOptions,
    providerSelectBaseOptions,
  ]);

  const providerSelectOptions = useMemo(() => {
    // A runtime route keeps its type, so it may only move to a provider the
    // deployment allows that type for.
    const baseOptions =
      editingRoute?.source === 'runtime'
        ? providerSelectBaseOptions.filter((option) =>
            optionSupportsRouteType(option, editingRoute.route_type as ProviderRouteType),
          )
        : providerSelectBaseOptions;
    if (!form.upstreamProvider || optionFor(baseOptions, form.upstreamProvider)) {
      return baseOptions;
    }
    return [
      ...baseOptions,
      {
        provider: form.upstreamProvider,
        label: form.upstreamProvider,
        kind: form.upstreamProvider,
        key_provider: form.upstreamProvider,
        default_base_url: form.baseUrl,
      },
    ];
  }, [editingRoute, form.baseUrl, form.upstreamProvider, providerSelectBaseOptions]);

  useEffect(() => {
    if (!editingRoute || !keyProvider) return undefined;
    let cancelled = false;
    setKeysLoading(true);
    listProviderKeys(keyProvider)
      .then((resp) => {
        if (!cancelled) setKeyOptions(resp.keys.filter((key) => key.id));
      })
      .catch((err) => {
        if (cancelled) return;
        setKeyOptions([]);
        toast.error(`Failed to load provider keys: ${routeErrorMessage(err)}`);
      })
      .finally(() => {
        if (!cancelled) setKeysLoading(false);
      });
    return () => {
      cancelled = true;
      setKeysLoading(false);
    };
  }, [editingRoute, keyProvider, toast]);

  useEffect(() => {
    if (!createFormOpen || !createKeyProvider) return undefined;
    let cancelled = false;
    setCreateKeysLoading(true);
    listProviderKeys(createKeyProvider)
      .then((resp) => {
        if (!cancelled) setCreateKeyOptions(resp.keys.filter((key) => key.id));
      })
      .catch((err) => {
        if (cancelled) return;
        setCreateKeyOptions([]);
        toast.error(`Failed to load provider keys: ${routeErrorMessage(err)}`);
      })
      .finally(() => {
        if (!cancelled) setCreateKeysLoading(false);
      });
    return () => {
      cancelled = true;
      setCreateKeysLoading(false);
    };
  }, [createFormOpen, createKeyProvider, toast]);

  useEffect(() => {
    if (!effortProvider || !effortModel || !effortUrl) return undefined;
    let cancelled = false;
    const timeout = window.setTimeout(() => {
      void previewRouteEffortPreset(
        effortProvider,
        effortModel,
        effortUrl,
        effortPin,
        effortRoutePath,
      )
        .then((preview) => {
          if (!cancelled) setEffortPreview({ key: effortPreviewKey, preview });
        })
        .catch(() => {
          // The gateway still applies its own default at save time.
        });
    }, 250);
    return () => {
      cancelled = true;
      window.clearTimeout(timeout);
    };
  }, [effortPreviewKey, effortProvider, effortModel, effortUrl, effortPin, effortRoutePath]);

  useEffect(() => {
    setDiscoveredOpenRouterProviderOptions([]);
    if (!activeOpenRouterProviderModelId.includes('/')) return undefined;
    let cancelled = false;
    const timeout = window.setTimeout(() => {
      setOpenRouterProvidersLoading(true);
      void listOpenRouterProviderOptions(activeOpenRouterProviderModelId)
        .then((resp) => {
          if (cancelled) return;
          setDiscoveredOpenRouterProviderOptions(resp.providers);
        })
        .catch(() => {
          // Keep the fallback options returned by the route list endpoint.
        })
        .finally(() => {
          if (!cancelled) setOpenRouterProvidersLoading(false);
        });
    }, 350);
    return () => {
      cancelled = true;
      window.clearTimeout(timeout);
    };
  }, [activeOpenRouterProviderModelId]);

  useEffect(() => {
    if (!createFormOpen) return;
    if (createProviderOptions.length === 0) {
      setCreateForm((current) => ({
        ...current,
        upstreamProvider: '',
        openRouterProvider: '',
        customOpenRouterProvider: '',
        openRouterSort: '',
        baseUrl: '',
        deploymentType: 'provider_api',
        apiKeyId: '',
        providerModelId: '',
      }));
      return;
    }
    if (optionFor(createProviderOptions, createForm.upstreamProvider)) return;
    const nextProvider = createProviderOptions[0];
    setCreateForm((current) => ({
      ...current,
      upstreamProvider: nextProvider.provider,
      openRouterProvider:
        nextProvider.provider === 'openrouter'
          ? (createOpenRouterProviderOptions[0]?.provider ?? OPENROUTER_PROVIDER_CUSTOM)
          : OPENROUTER_PROVIDER_AUTO,
      customOpenRouterProvider: '',
      openRouterSort: '',
      baseUrl: nextProvider.default_base_url,
      deploymentType:
        !createDeploymentTouched && (creatingModel || !isNimbus)
          ? inferDeploymentType(nextProvider.default_base_url)
          : current.deploymentType,
      apiKeyId: '',
      providerModelId: defaultProviderModelIdFor(nextProvider.provider, createTargetRoutes),
    }));
  }, [
    createDeploymentTouched,
    createFormOpen,
    createForm.upstreamProvider,
    createOpenRouterProviderOptions,
    createProviderOptions,
    createTargetRoutes,
    creatingModel,
    isNimbus,
  ]);

  const updateRoute = useCallback((updated: ProviderRoute) => {
    setRoutes((current) =>
      withModelLevels(current, updated).map((route) =>
        routeKey(route) === routeKey(updated) ? updated : route,
      ),
    );
  }, []);

  const replaceRouteWeight = useCallback((updated: RouteWeight) => {
    setRouteWeights((current) => {
      const key = routeWeightKey(updated);
      const replaced = current.map((weight) => (routeWeightKey(weight) === key ? updated : weight));
      return replaced.some((weight) => routeWeightKey(weight) === key)
        ? replaced
        : [...current, updated];
    });
  }, []);

  const replaceModelRoutes = useCallback((modelId: string, updated: ProviderRoute[]) => {
    setRoutes((current) => [...current.filter((route) => route.model_id !== modelId), ...updated]);
  }, []);

  const onUpstreamProviderChange = (upstreamProvider: string) => {
    const selected = optionFor(providerSelectOptions, upstreamProvider);
    setForm((current) => ({
      upstreamProvider,
      openRouterProvider:
        upstreamProvider === 'openrouter'
          ? current.openRouterProvider ||
            (editingRoute ? routeOpenRouterProvider(editingRoute) : OPENROUTER_PROVIDER_AUTO)
          : OPENROUTER_PROVIDER_AUTO,
      customOpenRouterProvider:
        upstreamProvider === 'openrouter' ? current.customOpenRouterProvider : '',
      openRouterSort:
        upstreamProvider === 'openrouter'
          ? (editingRoute?.openrouter_sort ?? current.openRouterSort)
          : '',
      baseUrl: selected?.default_base_url || current.baseUrl,
      deploymentType: upstreamProvider === current.upstreamProvider ? current.deploymentType : null,
      apiKeyId: '',
      providerModelId:
        editingRoute && upstreamProvider === routePrimaryUpstreamProvider(editingRoute)
          ? (editingRoute.provider_model_id ?? current.providerModelId)
          : defaultProviderModelIdFor(upstreamProvider, selectedRoutes),
      quotaLimit: current.quotaLimit,
      concurrencyLimit: current.concurrencyLimit,
    }));
  };

  const openAddForm = () => {
    const firstProvider = createProviderOptionsFor(
      providerSelectBaseOptions,
      emptyCreateForm.routeType,
      selectedRoutes,
    )[0];
    const availableOpenRouterProviders = openRouterProviderOptionsForCreate(
      openRouterSelectOptions,
      emptyCreateForm.routeType,
      selectedRoutes,
    );
    const nextOpenRouterProvider =
      firstProvider?.provider === 'openrouter'
        ? (availableOpenRouterProviders[0]?.provider ?? OPENROUTER_PROVIDER_CUSTOM)
        : OPENROUTER_PROVIDER_AUTO;
    setCreateForm({
      ...emptyCreateForm,
      deploymentType: isNimbus
        ? 'provider_api'
        : inferDeploymentType(firstProvider?.default_base_url),
      upstreamProvider: firstProvider?.provider ?? '',
      openRouterProvider: nextOpenRouterProvider,
      customOpenRouterProvider: '',
      openRouterSort: '',
      baseUrl: firstProvider?.default_base_url ?? '',
      providerModelId: firstProvider
        ? defaultProviderModelIdFor(firstProvider.provider, selectedRoutes)
        : '',
      // A starting point, not a copy: the admin confirms or changes each value
      // for this provider, and the route stores what was submitted.
      // Never its effort map: that names the values one server accepts.
      ...(selectedRoutes[0]?.capabilities
        ? { ...capabilityDraftFrom(selectedRoutes[0].capabilities), effortRows: [] }
        : emptyCapabilityDraft),
    });
    setCreateDeploymentTouched(false);
    setCreateKeyOptions([]);
    setVerifiedCreateSignature(null);
    setCreateError(null);
    setAddingRoute(true);
    setCreatingModel(false);
    setEditingRoute(null);
  };

  const openCreateModelForm = () => {
    const firstProvider = createProviderOptionsFor(
      providerSelectBaseOptions,
      emptyCreateForm.routeType,
      [],
    )[0];
    const availableOpenRouterProviders = openRouterProviderOptionsForCreate(
      openRouterSelectOptions,
      emptyCreateForm.routeType,
      [],
    );
    const nextOpenRouterProvider =
      firstProvider?.provider === 'openrouter'
        ? (availableOpenRouterProviders[0]?.provider ?? OPENROUTER_PROVIDER_CUSTOM)
        : OPENROUTER_PROVIDER_AUTO;
    setCreateForm({
      ...emptyCreateForm,
      deploymentType: inferDeploymentType(firstProvider?.default_base_url),
      upstreamProvider: firstProvider?.provider ?? '',
      openRouterProvider: nextOpenRouterProvider,
      customOpenRouterProvider: '',
      openRouterSort: '',
      baseUrl: firstProvider?.default_base_url ?? '',
      providerModelId: '',
    });
    setCreateDeploymentTouched(false);
    setNewModelId('');
    setNewModelStrategy('fixed');
    setNewModelRequiredRole('admin');
    setCreateKeyOptions([]);
    setVerifiedCreateSignature(null);
    setCreateError(null);
    setCreatingModel(true);
    setAddingRoute(false);
    setEditingRoute(null);
  };

  const onCreateProviderChange = (upstreamProvider: string) => {
    const selected = optionFor(createProviderOptions, upstreamProvider);
    setCreateForm((current) => {
      const nextBaseUrl = selected?.default_base_url || current.baseUrl;
      return {
        ...current,
        upstreamProvider,
        openRouterProvider:
          upstreamProvider === 'openrouter'
            ? (createOpenRouterProviderOptions[0]?.provider ?? OPENROUTER_PROVIDER_CUSTOM)
            : OPENROUTER_PROVIDER_AUTO,
        customOpenRouterProvider: '',
        openRouterSort: '',
        baseUrl: nextBaseUrl,
        deploymentType:
          !createDeploymentTouched && (creatingModel || !isNimbus)
            ? inferDeploymentType(nextBaseUrl)
            : current.deploymentType,
        apiKeyId: '',
        providerModelId: defaultProviderModelIdFor(upstreamProvider, createTargetRoutes),
      };
    });
  };

  const onCreateRouteTypeChange = (routeType: ProviderRouteType) => {
    if (!routeTypeAllowedForStrategy(routeType, createIsRoutewise)) return;
    const nextOpenRouterOptions = openRouterProviderOptionsForCreate(
      openRouterSelectOptions,
      routeType,
      createTargetRoutes,
    );
    const nextProvider = createProviderOptionsFor(
      providerSelectBaseOptions,
      routeType,
      createTargetRoutes,
    )[0];
    setCreateForm((current) => {
      const nextBaseUrl = nextProvider?.default_base_url ?? '';
      return {
        ...current,
        routeType,
        upstreamProvider: nextProvider?.provider ?? '',
        openRouterProvider:
          nextProvider?.provider === 'openrouter'
            ? (nextOpenRouterOptions[0]?.provider ?? OPENROUTER_PROVIDER_CUSTOM)
            : OPENROUTER_PROVIDER_AUTO,
        customOpenRouterProvider: '',
        openRouterSort: '',
        baseUrl: nextBaseUrl,
        deploymentType:
          !createDeploymentTouched && (creatingModel || !isNimbus)
            ? inferDeploymentType(nextBaseUrl)
            : current.deploymentType,
        apiKeyId: '',
        providerModelId: nextProvider
          ? defaultProviderModelIdFor(nextProvider.provider, createTargetRoutes)
          : '',
      };
    });
  };

  const closeRouteEdit = () => {
    if (confirmation.busy) return;
    setRouteEditError(null);
    setEditingRoute(null);
  };

  const closeCreateForm = () => {
    if (confirmation.busy) return;
    setAddingRoute(false);
    setCreatingModel(false);
  };

  // Both route dialogs stay open on a backdrop click, but Escape dismisses them
  // like the confirmation dialog that can sit on top.
  useEffect(() => {
    if (!createFormOpen && !editingRoute) return undefined;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || confirmation.busy || confirmation.open) return;
      if (createFormOpen) closeCreateForm();
      else closeRouteEdit();
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  });

  /**
   * Save a route, with `save(password)` making the write. When the gateway asks
   * the administrator to confirm -- the route would send the provider's stored
   * keys to a host, port or scheme none of its routes uses, or `prompt` says
   * what else the save changes -- the dialog asks for the password, or the
   * code or single sign-on the account confirms with, and saves again with the
   * answer; its failures stay in the dialog. Resolves to why the first save
   * failed otherwise, as `confirmation.perform` does.
   */
  const performRouteSave = async (
    save: (password?: string) => Promise<void>,
    baseUrl: string,
    prompt?: RouteSavePrompt,
  ): Promise<string | null> => {
    let asked = false;
    const failure = await confirmation.perform({
      run: async () => {
        try {
          await save();
        } catch (err) {
          if (!asksForConfirmation(err)) throw new Error(routeErrorMessage(err));
          asked = true;
        }
      },
    });
    if (!asked) return failure;
    savePassword.current = '';
    confirmation.request({
      title: prompt?.title ?? "Send the provider's keys to a new address?",
      confirmLabel: prompt?.confirmLabel ?? 'Save route',
      busyLabel: 'Saving…',
      body: (
        <div className="space-y-2">
          <p>
            {prompt ? (
              prompt.body
            ) : (
              <>
                Saving checks the route at <code className="text-[12px]">{baseUrl}</code>, which
                sends the provider&apos;s stored API keys to a host, port or scheme none of its
                routes uses yet.
              </>
            )}
            {confirmsWithoutPassword ? null : ' Confirm with your password.'}
          </p>
          <ReauthPassword valueRef={savePassword} label="Your password" />
        </div>
      ),
      run: async () => {
        const given = savePassword.current;
        if (!given && !confirmsWithoutPassword) {
          throw new Error(prompt?.missingPassword ?? 'Enter your password to save this route.');
        }
        try {
          // An empty password: a code or a fresh single sign-on confirms instead.
          await spendSso(() => save(given));
        } catch (err) {
          throw new Error(routeErrorMessage(err));
        }
        savePassword.current = '';
      },
    });
    return null;
  };

  const onSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!editingRoute || !editRoutePayload) return;
    const connectionChanged = routeEditChanges.length > 0;
    const capabilitySave = editCapabilitySave;
    if (!connectionChanged && !capabilitySave) return;
    if (connectionChanged && !editFormValid) {
      setRouteEditError(
        !quotaLimitValid
          ? 'Local daily quota must be a positive whole number.'
          : !concurrencyLimitValid
            ? 'Local concurrency limit must be a positive whole number.'
            : !formOpenRouterProviderValid
              ? 'Enter a valid custom OpenRouter provider slug.'
              : 'Fill in the provider, base URL and provider model ID.',
      );
      return;
    }
    if (editCapabilitiesInvalid) {
      setRouteEditError(CAPABILITY_FIELDS_INVALID);
      return;
    }
    setRouteEditError(null);
    const target = editingRoute;
    const payload = editRoutePayload;
    // One request saves everything: a target edit carries the capability
    // change, and the gateway restores both if either fails. The editor closes once
    // the route is saved; a failure keeps it, and its drafts, open.
    const save = async (password?: string) => {
      let updated: ProviderRoute;
      if (connectionChanged) {
        const body = {
          ...payload,
          ...capabilitySave,
          ...(password === undefined ? {} : { password }),
        };
        updated =
          target.source === 'runtime'
            ? await updateProviderRouteCandidate(target.model_id, target.route_id, body)
            : await updateProviderRoute(target.model_id, target.route_id, body);
      } else if (capabilitySave && 'capabilities' in capabilitySave) {
        updated = await updateProviderRouteCapabilities(
          target.model_id,
          target.route_id,
          capabilitySave.capabilities,
        );
      } else {
        updated = await resetProviderRouteCapabilities(target.model_id, target.route_id);
      }
      if (updated.endpoint_id !== target.endpoint_id) refreshAfterRouteChange();
      updateRoute(updated);
      dropConcurrencyDraft(routeKey(target));
      dropConcurrencyDraft(routeKey(updated));
      setEditingRoute(null);
      toast.success('Provider route updated');
    };
    const failure = await performRouteSave(save, payload.base_url);
    if (failure) setRouteEditError(failure);
  };

  const onVerify = async () => {
    if (!editingRoute || !editRoutePayload || !editFormValid || !editVerificationSignature) return;
    const key = routeKey(editingRoute);
    setVerifyingKey(key);
    try {
      await verifyProviderRoute(editingRoute.model_id, editingRoute.route_id, editRoutePayload);
      setVerifiedEditSignature(editVerificationSignature);
      toast.success('Provider route verified');
    } catch (err) {
      setVerifiedEditSignature(null);
      toast.error(`Verify failed: ${routeErrorMessage(err)}`);
    } finally {
      setVerifyingKey(null);
    }
  };

  const onCreateSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    // createFormValid already requires it; this check narrows the type.
    if (!createFormValid || !runtimeCapabilities) return;
    const model = creatingModel;
    const capabilities = runtimeCapabilities;
    // A new model and an added route both declare their own capabilities.
    const routePayload = { ...createRoutePayload, capabilities };
    const modelPayload = model
      ? {
          ...createRoutePayload,
          model_id: newModelIdValue,
          strategy: newModelStrategy,
          required_role: newModelRequiredRole,
          // Native prices in the runtime's accounting currency.
          prices: runtimePricing,
          currency: money.currency,
          capabilities,
        }
      : null;
    const targetModel = selectedModel;
    setCreateError(null);
    // The form closes once the model or route exists; a failure keeps it, and its values, open.
    const save = async (password?: string) => {
      const confirmed = password === undefined ? {} : { password };
      const created = modelPayload
        ? await createProviderRouteModel({ ...modelPayload, ...confirmed })
        : await createProviderRouteCandidate(targetModel, { ...routePayload, ...confirmed });
      setRoutes((current) => [...withModelLevels(current, created), created]);
      if (model) {
        router.refresh();
        setSelectedModel(created.model_id);
        setUnlistedModel(null);
        resetInlineDrafts();
      }
      setAddingRoute(false);
      setCreatingModel(false);
      setVerifiedCreateSignature(null);
      toast.success(model ? 'Model created' : 'Provider route added');
    };
    // A model accounts other than administrators may use is confirmed whether
    // or not its route sends the provider's keys somewhere new. An admin-only
    // model is confirmed too when an application has its id reserved, whose
    // users reach it whatever its role, as well as when its route sends the
    // keys somewhere new. Both come back with the same error code, and the
    // console goes by the code, not by the words of the gateway's message, so
    // its prompt names both.
    const visibleTo = MODEL_ROLE_OPTIONS.find((option) => option.value === newModelRequiredRole);
    const prompt: RouteSavePrompt | undefined =
      modelPayload && newModelRequiredRole !== 'admin'
        ? {
            title: 'Create a model other accounts may use?',
            body: (
              <>
                Once it is created, <code className="text-[12px]">{modelPayload.model_id}</code> is
                visible to {(visibleTo?.label ?? newModelRequiredRole).toLowerCase()}: accounts
                other than administrators may use it at once. Saving also checks its route at{' '}
                <code className="text-[12px]">{routePayload.base_url}</code> with the
                provider&apos;s stored API keys.
              </>
            ),
            confirmLabel: 'Create model',
            missingPassword: 'Enter your password to create this model.',
          }
        : modelPayload
          ? {
              title: 'Confirm creating this model?',
              body: (
                <>
                  Saving checks the route at{' '}
                  <code className="text-[12px]">{routePayload.base_url}</code> with the
                  provider&apos;s stored API keys. Creating the model needs your confirmation when
                  that sends the keys to a host, port or scheme none of the provider&apos;s routes
                  uses yet, or when an application has{' '}
                  <code className="text-[12px]">{modelPayload.model_id}</code> reserved: a reserved
                  model serves every user of that application, whatever role it requires.
                </>
              ),
              confirmLabel: 'Create model',
              missingPassword: 'Enter your password to create this model.',
            }
          : undefined;
    const failure = await performRouteSave(save, routePayload.base_url, prompt);
    if (failure) setCreateError(failure);
  };

  const onCreateVerify = async () => {
    if (!createFormValid) return;
    // createFormValid already requires it; this check narrows the type.
    if (!runtimeCapabilities) return;
    setVerifyingCreateRoute(true);
    try {
      if (creatingModel) {
        await verifyProviderRouteModel({
          ...createRoutePayload,
          model_id: newModelIdValue,
          strategy: newModelStrategy,
          required_role: newModelRequiredRole,
          prices: runtimePricing,
          currency: money.currency,
          capabilities: runtimeCapabilities,
        });
      } else {
        await verifyProviderRouteCandidate(selectedModel, {
          ...createRoutePayload,
          capabilities: runtimeCapabilities,
        });
      }
      setVerifiedCreateSignature(createVerificationSignature);
      toast.success(creatingModel ? 'Model route verified' : 'Provider route verified');
    } catch (err) {
      setVerifiedCreateSignature(null);
      toast.error(`Verify failed: ${routeErrorMessage(err)}`);
    } finally {
      setVerifyingCreateRoute(false);
    }
  };

  const routeTarget = (route: ProviderRoute) => `${route.model_id} / ${route.provider}`;
  const weightKeyFor = (route: ProviderRoute) =>
    routeWeightKey({ model_id: route.model_id, endpoint_id: route.endpoint_id });
  const effectiveWeightFor = (route: ProviderRoute) =>
    routeWeightByKey.get(weightKeyFor(route))?.effective_weight ?? route.effective_weight;
  const dropWeightDraft = (key: string) =>
    setDraftWeights((current) => {
      const next = { ...current };
      delete next[key];
      return next;
    });
  const dropConcurrencyDraft = (key: string) => {
    setDraftConcurrencyLimits((current) => {
      const next = { ...current };
      delete next[key];
      return next;
    });
    setConcurrencyErrors((current) => {
      const next = { ...current };
      delete next[key];
      return next;
    });
  };
  // Drafts belong to the model they were made for. The model can only switch
  // once none of them is a change, so this drops nothing unsaved.
  const resetInlineDrafts = () => {
    setDraftStrategy(null);
    setCloudDraft(null);
    setStrategyError(null);
    setDraftWeights({});
    setWeightsError(null);
    setDraftConcurrencyLimits({});
    setConcurrencyErrors({});
  };

  // Both weighted Nimbus pools share one draft. An invalid draft counts as a
  // change so Save can say what to fix. A deleted route has no weight to edit.
  const weightEditableRoutes = isRoutewise
    ? EMPTY_PROVIDER_ROUTES
    : isNimbus
      ? [
          ...(nimbusShowLocalWeights ? nimbusLocalRoutes : []),
          ...(nimbusUsesRoutewise ? [] : nimbusRemoteRoutes),
        ]
      : selectedRoutes;
  const weightChanges = weightEditableRoutes.flatMap((route) => {
    if (route.removed) return [];
    const key = weightKeyFor(route);
    const draft = draftWeights[key];
    if (draft === undefined) return [];
    const before = effectiveWeightFor(route);
    const parsed = parseWeightDraft(draft);
    if (parsed !== null && parsed === before) return [];
    return [{ route, key, before, parsed }];
  });

  // A runtime OpenRouter concurrency limit, edited in its own row.
  const concurrencyDraftFor = (route: ProviderRoute) => {
    const draft = draftConcurrencyLimits[routeKey(route)];
    if (draft === undefined) return { changed: false, parsed: route.concurrency_limit };
    const trimmed = draft.trim();
    if (trimmed === '' && route.concurrency_limit == null) return { changed: false, parsed: null };
    const parsed = /^\d+$/.test(trimmed) ? Number.parseInt(trimmed, 10) : null;
    return { changed: parsed === null || parsed !== route.concurrency_limit, parsed };
  };
  const limitsChanged =
    usesRoutewise &&
    selectedRoutes.some(
      (route) =>
        !route.removed && canEditConcurrencyLimit(route) && concurrencyDraftFor(route).changed,
    );

  const weightsChanged = weightChanges.length > 0;
  const nimbusLocalChanged =
    isNimbus && weightChanges.some(({ route }) => usesNimbusAdmission(route));
  const nimbusRemoteChanged = nimbusUsesRoutewise
    ? limitsChanged
    : isNimbus && weightChanges.some(({ route }) => !usesNimbusAdmission(route));
  const strategyChanged =
    (draftStrategy !== null && draftStrategy !== strategy) || cloudDraft !== null;
  const inlineChanged = weightsChanged || strategyChanged || limitsChanged;
  // The offload panel keeps drafts for the selected model too, and drops
  // them when it changes; it reports whether a draft is unsaved, a
  // confirmation open or a write running.
  const [panelEditing, setPanelEditing] = useState({ offload: false });
  const onOffloadEditingChange = useCallback(
    (active: boolean) => setPanelEditing((prev) => ({ ...prev, offload: active })),
    [],
  );
  const panelOpen = panelEditing.offload || editingEngine;
  // An engine being edited guards itself (NimbusInstanceEditor).
  useLeaveGuard(
    inlineChanged || panelEditing.offload || editingRoute !== null || createFormOpen ? 1 : 0,
  );
  // Switching model, directly or by creating one, would drop any unsaved draft.
  // The route and create dialogs are modal, but their drafts belong
  // to this model too, as do an open confirmation and a write still running.
  // Unchanged fields hold nothing back.
  const modelLocked =
    inlineChanged ||
    panelOpen ||
    editingRoute !== null ||
    createFormOpen ||
    confirmation.open ||
    confirmation.busy;
  // So would switching the routing policy: it unmounts the offload panel of
  // the current policy and swaps the table's weights for limits or back.
  const policyHeld = weightsChanged || limitsChanged || panelOpen;

  // Reset config and Delete discard what the route had, so they ask first. Each
  // `run` throws on failure, so the confirmation stays open with the error and
  // the same action can be retried.
  const confirmResetYaml = (route: ProviderRoute) =>
    confirmation.request({
      title: `Reset ${routeTarget(route)}?`,
      body: (
        <p>
          The changes made in the console are removed, and the route goes back to the values in the
          model catalog.
        </p>
      ),
      confirmLabel: 'Reset',
      busyLabel: 'Resetting…',
      tone: 'danger',
      run: async () => {
        const key = routeKey(route);
        setResettingKey(key);
        try {
          const updated = await deleteProviderRoute(route.model_id, route.route_id);
          updateRoute(updated);
          setEditingRoute((current) => (current && routeKey(current) === key ? null : current));
          toast.success('Reset route to config');
        } finally {
          setResettingKey(null);
        }
      },
    });

  const refreshAfterRouteChange = () => {
    void listRouteWeights()
      .then(setRouteWeights)
      .catch(() => undefined);
    void loadOffloadRoutes();
  };

  const confirmDeleteRoute = (route: ProviderRoute) => {
    if (selectedOffload?.route_id === route.route_id) {
      toast.error(
        `${route.route_id} is this model's offload route. Clear the offload route first, then delete it.`,
      );
      return;
    }
    const runtime = route.source === 'runtime';
    const lastRoute = selectedRoutes.filter((item) => !item.removed).length === 1;
    if (lastRoute && dynamicEngineCount > 0) {
      toast.error(
        'Remove the local Nimbus engines before deleting this model. Stop managed processes first.',
      );
      return;
    }
    if (lastRoute && (editingEngine || cloudDraft)) {
      toast.error('Save or discard the Nimbus changes before deleting this model.');
      return;
    }
    // A catalog model lists its catalog routes, deleted ones too; a model
    // created in the console lists runtime routes only. Deleting a catalog
    // model's last route takes the model out of the model catalog, with who
    // may use it, so the administrator confirms it.
    const removesModel =
      (lastRoute && selectedRoutes.some((item) => item.source !== 'runtime')) ||
      catalogRemovalAsked.current.has(route.model_id);
    const restoredSettings =
      isNimbus && !weightEditableRoutes.includes(route) ? 'saved settings' : 'edits and weight';
    deletePassword.current = '';
    confirmation.request({
      title: `Delete ${runtime ? 'runtime' : 'config'} route ${route.route_id}?`,
      body: (
        <div className="space-y-2">
          <p>
            {removesModel
              ? `It is the last route of ${route.model_id}, so the model is removed from the configuration. It stops serving now, stays gone after restarts, and cannot be undone.`
              : runtime
                ? lastRoute
                  ? `It is the last route of ${route.model_id}, so the model is deleted too. This cannot be undone.`
                  : 'It stops serving now and its saved configuration is deleted from the database. This cannot be undone: add the route again to bring it back.'
                : `It stops serving now and stays deleted after restarts. You can bring it back with Restore, together with its ${restoredSettings}. Reset config is different: it only discards edits.`}
            {removesModel && !confirmsWithoutPassword ? ' Confirm with your password.' : null}
          </p>
          {removesModel ? <ReauthPassword valueRef={deletePassword} label="Your password" /> : null}
        </div>
      ),
      confirmLabel: 'Delete',
      busyLabel: 'Deleting…',
      tone: 'danger',
      run: async () => {
        const given = deletePassword.current;
        if (removesModel && !given && !confirmsWithoutPassword) {
          throw new Error('Enter your password to remove this model.');
        }
        // An empty password: a code or a fresh single sign-on confirms instead.
        const password = removesModel ? given : undefined;
        const remove = () =>
          runtime
            ? deleteProviderRouteCandidate(route.model_id, route.route_id, password)
            : removeProviderRoute(route.model_id, route.route_id, password);
        const key = routeKey(route);
        setDeletingKey(key);
        try {
          const updated = removesModel ? await spendSso(remove) : await remove();
          deletePassword.current = '';
          catalogRemovalAsked.current.delete(route.model_id);
          replaceModelRoutes(updated.model_id ?? route.model_id, updated.routes);
          if (!updated.routes.length) {
            // Stop polling and drop the deleted model's controls immediately.
            setSelectedModel(models.find((model) => model !== route.model_id) ?? '');
            resetInlineDrafts();
          }
          setEditingRoute((current) => (current && routeKey(current) === key ? null : current));
          // A deleted route has no weight or limit to edit; Restore starts it afresh.
          dropWeightDraft(weightKeyFor(route));
          dropConcurrencyDraft(key);
          toast.success(
            // The gateway's answer, not the console's view, says whether the model went.
            removesModel && updated.routes.length === 0
              ? 'Model removed from the configuration'
              : runtime
                ? 'Provider route deleted'
                : 'Config route deleted; Restore brings it back',
          );
          refreshAfterRouteChange();
        } catch (err) {
          if (!removesModel && asksForConfirmation(err)) {
            // The route was the catalog model's last after all, which the
            // console's view did not show: the next delete asks.
            catalogRemovalAsked.current.add(route.model_id);
            throw new Error(
              'Removing this model from the model catalog needs your password. Cancel, then delete the route again to confirm it.',
            );
          }
          throw new Error(routeErrorMessage(err));
        } finally {
          setDeletingKey(null);
        }
      },
    });
  };

  // Disable, Enable, Restore and a weight Reset act on the click: each is undone
  // from the same row. A failure shows in a toast.
  const setRouteDisabled = async (route: ProviderRoute, disabled: boolean) => {
    const failure = await confirmation.perform({
      run: async () => {
        setTogglingKey(routeKey(route));
        try {
          const updated = await updateProviderRouteState(route.model_id, route.route_id, {
            disabled,
          });
          updateRoute(updated);
          toast.success(`${disabled ? 'Disabled' : 'Enabled'} ${route.route_id}.`);
          refreshAfterRouteChange();
        } catch (err) {
          throw new Error(routeErrorMessage(err));
        } finally {
          setTogglingKey(null);
        }
      },
    });
    if (failure) toast.error(`${disabled ? 'Disable' : 'Enable'} failed: ${failure}`);
  };

  // Allow or forbid batch work on a route, or let it follow its locality
  // (null). Acts on the click, as Disable does, unless it would leave the model
  // with no route batch work may use: its queued batch requests would then fail.
  const setRouteBatch = (route: ProviderRoute, allowed: boolean | null) => {
    const willAllow = allowed ?? route.batch_allowed_default;
    const write = async () => {
      setBatchKey(routeKey(route));
      try {
        const updated = await updateProviderRouteBatch(route.model_id, route.route_id, {
          batch_allowed: allowed,
        });
        updateRoute(updated);
        toast.success(
          allowed === null
            ? `${route.route_id} follows its default for batch work (${
                updated.batch_allowed ? 'allowed' : 'not allowed'
              }).`
            : `${allowed ? 'Allowed' : 'Stopped'} batch work on ${route.route_id}.`,
        );
      } catch (err) {
        throw new Error(routeErrorMessage(err));
      } finally {
        setBatchKey(null);
      }
    };
    const anotherBatchRoute = selectedRoutes.some(
      (item) => routeKey(item) !== routeKey(route) && !item.removed && item.batch_allowed,
    );
    if (!willAllow && route.batch_allowed && !anotherBatchRoute) {
      confirmation.request({
        title: `Stop batch work on ${route.model_id}?`,
        body: (
          <p>
            {route.route_id} is the only route of {route.model_id} batch work may use. Without it,
            new batches for {route.model_id} are refused, and its queued batch requests fail when
            their turn comes.
          </p>
        ),
        confirmLabel: 'Stop batch work',
        busyLabel: 'Stopping…',
        tone: 'danger',
        run: write,
      });
      return;
    }
    void confirmation.perform({ run: write }).then((failure) => {
      if (failure) toast.error(`Batch change failed: ${failure}`);
    });
  };

  const restoreRoute = async (route: ProviderRoute) => {
    const failure = await confirmation.perform({
      run: async () => {
        setDeletingKey(routeKey(route));
        try {
          const updated = await restoreProviderRoute(route.model_id, route.route_id);
          replaceModelRoutes(updated.model_id ?? route.model_id, updated.routes);
          toast.success(`Restored ${route.route_id}.`);
          refreshAfterRouteChange();
        } catch (err) {
          throw new Error(routeErrorMessage(err));
        } finally {
          setDeletingKey(null);
        }
      },
    });
    if (failure) toast.error(`Restore failed: ${failure}`);
  };

  // Weight writes return a weight row without the updated reasoning coverage.
  // Refresh only this model, including after a partially successful bulk save.
  const refreshCoverage = async (model: string) => {
    try {
      const { routes } = await listProviderRoutes();
      replaceModelRoutes(
        model,
        routes.filter((route) => route.model_id === model),
      );
    } catch {
      toast.error('Could not refresh reasoning coverage. Reload before editing mappings.');
    }
  };

  // The runtime override goes, and the route is back on its configured weight.
  const resetWeight = async (route: ProviderRoute) => {
    const key = weightKeyFor(route);
    const failure = await confirmation.perform({
      run: async () => {
        setSavingWeightKey(key);
        try {
          const updated = await clearRouteWeight(route.model_id, route.endpoint_id);
          replaceRouteWeight(updated);
          dropWeightDraft(key);
          if (
            route.model_reasoning_coverage &&
            (effectiveWeightFor(route) === 0 || updated.effective_weight === 0)
          ) {
            await refreshCoverage(route.model_id);
          }
          toast.success(`Cleared ${route.endpoint_id} weight override.`);
          void loadOffloadRoutes();
        } finally {
          setSavingWeightKey(null);
        }
      },
    });
    if (failure) toast.error(`Weight reset failed: ${failure}`);
  };

  // Preserve unsaved cloud inputs across this administrator's local engine edits.
  // Ordinary status polling must not move the version of an open draft.
  const refreshEngines = (before: NimbusInstances, after: NimbusInstances) => {
    setCloudDraft((draft) =>
      draft &&
      draft.version.epoch === before.epoch &&
      draft.version.revision === before.revision &&
      before.strategy === after.strategy &&
      before.model.active === after.model.active &&
      before.model.cloud_max_input_tokens === after.model.cloud_max_input_tokens &&
      before.model.remote_strategy === after.model.remote_strategy &&
      before.model.cloud_ttft?.fixed_ms === after.model.cloud_ttft?.fixed_ms &&
      before.model.cloud_ttft?.per_input_token_ms === after.model.cloud_ttft?.per_input_token_ms
        ? { ...draft, version: after }
        : draft,
    );
    void loadRoutes();
  };

  // Routing policy: chosen in place, written on Save.
  const discardStrategy = () => {
    if (confirmation.busy || editingEngine) return;
    setDraftStrategy(null);
    setCloudDraft(null);
    setStrategyError(null);
  };

  const saveStrategy = async () => {
    const model = selectedModel;
    const next = draftStrategy ?? strategy;
    if (
      !model ||
      !strategyChanged ||
      !isSwitchableRouteStrategy(next) ||
      policyHeld ||
      catalogRouter
    )
      return;
    setStrategyError(null);
    const failure = await confirmation.perform({
      key: `${model} routing policy`,
      run: async () => {
        if (isNimbus || next === 'nimbus' || dynamicEngineCount > 0 || cloudDraft !== null) {
          if (!cloud || nimbus.isError)
            throw new Error('Reload local engines before saving the routing policy.');
          const { version } = cloud;
          const { engines, remote_strategy, cloud_ttft, cloud_max_input_tokens } = version.model;
          const input =
            next === 'nimbus'
              ? readNimbusPolicy(cloud)
              : { strategy: next, engines, remote_strategy, cloud_ttft, cloud_max_input_tokens };
          if (
            next === 'nimbus' &&
            !isNimbus &&
            !engines.some((engine) => !engine.disabled && engine.weight > 0) &&
            !nimbusLocalRoutes.some(
              (route) => !route.removed && !route.disabled && effectiveWeightFor(route) > 0,
            )
          ) {
            throw new Error(
              'Add or enable a local engine with a positive weight before enabling Nimbus.',
            );
          }
          await saveNimbusModel(version, model, input);
          await Promise.all([loadRoutes(), nimbus.refetch()]);
        } else {
          const updated = await updateProviderRouteStrategy(model, next);
          replaceModelRoutes(updated.model_id ?? model, updated.routes);
          await nimbus.refetch();
        }
        setEditingRoute(null);
        // Nothing else was changed (the save waits until it is not), so the
        // controls the new policy shows start from what is saved.
        resetInlineDrafts();
        toast.success('Routing policy updated');
        void loadOffloadRoutes();
      },
    });
    if (failure) setStrategyError(failure);
  };

  const discardWeights = () => {
    if (confirmation.busy) return;
    setDraftWeights({});
    setWeightsError(null);
  };

  const saveWeights = async () => {
    if (weightChanges.length === 0) return;
    if (weightChanges.some((change) => change.parsed === null)) {
      setWeightsError('Weight must be a non-negative number.');
      return;
    }
    setWeightsError(null);
    const model = selectedModel;
    const pending = weightChanges.map((change) => ({ ...change, weight: change.parsed as number }));
    // One request per route: a failure keeps only the weights still unsaved.
    const failure = await confirmation.perform({
      key: `${model} weights`,
      run: async () => {
        try {
          await writeEach(
            pending,
            ({ route }) => route.endpoint_id,
            async ({ route, key, weight }) => {
              const updated = await setRouteWeight(route.model_id, route.endpoint_id, weight);
              replaceRouteWeight(updated);
              dropWeightDraft(key);
            },
          );
        } finally {
          if (
            pending.some(
              ({ route, before, weight }) =>
                route.model_reasoning_coverage && (before === 0 || weight === 0),
            )
          ) {
            await refreshCoverage(model);
          }
          void loadOffloadRoutes();
        }
        toast.success(
          pending.length === 1
            ? `Updated ${pending[0].route.endpoint_id} weight.`
            : `Updated ${pending.length} weights.`,
        );
      },
    });
    setWeightsError(failure);
  };

  // Each row's limit is saved, or discarded, on its own; another row's draft is
  // never touched.
  const discardConcurrencyLimit = (route: ProviderRoute) => {
    if (confirmation.busy) return;
    dropConcurrencyDraft(routeKey(route));
  };

  const saveConcurrencyLimit = async (route: ProviderRoute) => {
    const key = routeKey(route);
    const { changed, parsed } = concurrencyDraftFor(route);
    if (!changed) return;
    if (parsed === null || parsed < 1) {
      setConcurrencyErrors((current) => ({
        ...current,
        [key]: 'Concurrency limit must be a positive integer.',
      }));
      return;
    }
    setConcurrencyErrors((current) => {
      const next = { ...current };
      delete next[key];
      return next;
    });
    const failure = await confirmation.perform({
      key: `${route.endpoint_id} concurrency limit`,
      run: async () => {
        const updated = await updateProviderRouteCandidate(route.model_id, route.route_id, {
          concurrency_limit: parsed,
        });
        updateRoute(updated);
        dropConcurrencyDraft(key);
        toast.success('Concurrency limit updated');
      },
    });
    if (failure) setConcurrencyErrors((current) => ({ ...current, [key]: failure }));
  };

  const renderRouteRow = (
    route: ProviderRoute,
    options: {
      columns: string;
      showCandidate: boolean;
      metricColumn: 'none' | 'limit' | 'weight';
    },
  ) => {
    const key = routeKey(route);
    const isEditing = editingRoute ? routeKey(editingRoute) === key : false;
    const targetProvider = routePrimaryProvider(route);
    const targetUpstreamProvider = routePrimaryUpstreamProvider(route);
    const targetOpenRouterProvider = routeOpenRouterProvider(route);
    const weightKey = routeWeightKey({
      model_id: route.model_id,
      endpoint_id: route.endpoint_id,
    });
    const routeWeight = routeWeightByKey.get(weightKey);
    const yamlWeight = routeWeight?.yaml_weight ?? route.yaml_weight;
    const effectiveWeight = routeWeight?.effective_weight ?? route.effective_weight;
    const draftWeight = draftWeights[weightKey] ?? formatWeight(effectiveWeight);
    const draftWeightInvalid = parseWeightDraft(draftWeight) === null;
    const weightChanged = weightChanges.some((change) => change.key === weightKey);
    const isSavingWeight = savingWeightKey === weightKey;
    const hasWeightOverride = routeWeight?.override_weight != null;
    const routeRemoved = route.removed === true;
    // Disabled by its flag, or by a weight of 0 (how Disable worked
    // before the flag): either way routing sends it nothing.
    const routeDisabled = route.disabled === true || effectiveWeight <= 0;
    const canDisableRoute = !routeRemoved && !routeDisabled;
    // A weight of 0 from the model catalog is not something Enable can undo.
    const canEnableRoute =
      !routeRemoved && (route.disabled === true || routeWeight?.override_weight === 0);
    const isToggling = togglingKey === key;
    const editableConcurrencyLimit = canEditConcurrencyLimit(route);
    const draftConcurrencyLimit =
      draftConcurrencyLimits[key] ?? String(route.concurrency_limit ?? '');
    const concurrencyLimitChanged = concurrencyDraftFor(route).changed;
    const isOffloadRoute = selectedOffload?.route_id === route.route_id;

    return (
      <div
        key={key}
        className={`grid gap-3 px-4 py-4 md:grid-cols-2 ${options.columns} ${
          isEditing ? 'bg-gray-50' : 'bg-white'
        }`}
      >
        {options.showCandidate && (
          <div className="min-w-0">
            <div className="text-[11px] font-semibold uppercase tracking-wide text-gray-500 lg:hidden">
              Candidate
            </div>
            <div className="font-medium text-gray-900">{routeTypeLabel(route.route_type)}</div>
            <div className="mt-1 break-all font-mono text-[11px] leading-5 text-gray-500">
              {route.endpoint_id}
            </div>
          </div>
        )}
        <div className="min-w-0">
          <div className="text-[11px] font-semibold uppercase tracking-wide text-gray-500 lg:hidden">
            Target
          </div>
          <div className="flex flex-wrap items-center gap-x-2 gap-y-1 font-medium text-gray-800">
            <span>{providerLabel(providerSelectBaseOptions, targetProvider)}</span>
            {targetProvider !== targetUpstreamProvider && (
              <>
                <span className="text-gray-300">→</span>
                <span>{providerLabel(providerSelectBaseOptions, targetUpstreamProvider)}</span>
              </>
            )}
          </div>
          {!options.showCandidate && (
            <div className="mt-0.5 break-all font-mono text-[11px] leading-5 text-gray-500">
              {route.endpoint_id}
            </div>
          )}
          {targetUpstreamProvider === 'openrouter' && targetOpenRouterProvider && (
            <div className="mt-1 text-[11px] leading-5 text-gray-500">
              OpenRouter provider:{' '}
              {openRouterProviderLabel(openRouterSelectOptions, targetOpenRouterProvider)}
            </div>
          )}
          {targetUpstreamProvider === 'openrouter' && !targetOpenRouterProvider && (
            <div className="mt-1 text-[11px] leading-5 text-gray-500">
              OpenRouter routing:{' '}
              {route.openrouter_sort ? `Sort by ${route.openrouter_sort}` : 'Auto'}
            </div>
          )}
          <div className="mt-1 break-all text-[11px] leading-5 text-gray-500">{route.base_url}</div>
          <div className="mt-1 break-all font-mono text-[12px] leading-5 text-gray-600">
            {route.provider_model_id ?? '—'}
          </div>
        </div>
        <div className="min-w-0 text-gray-600">
          <div className="text-[11px] font-semibold uppercase tracking-wide text-gray-500 lg:hidden">
            API key
          </div>
          <div className="break-words leading-5">{keyLabel(route)}</div>
        </div>
        {options.metricColumn !== 'none' && (
          <div className="text-gray-600">
            <div className="text-[11px] font-semibold uppercase tracking-wide text-gray-500 lg:hidden">
              {options.metricColumn === 'limit' ? 'Limit' : 'Weight'}
            </div>
            {routeRemoved ? (
              <div>—</div>
            ) : options.metricColumn === 'limit' ? (
              editableConcurrencyLimit ? (
                <div>
                  <input
                    aria-label={`Concurrency limit for ${route.endpoint_id}`}
                    className={`h-8 w-20 rounded-md border bg-white px-2 text-right text-[13px] tabular-nums text-gray-900 focus:border-gray-400 focus:outline-none ${
                      concurrencyLimitChanged ? 'border-amber-400' : 'border-gray-300'
                    }`}
                    disabled={confirmation.busy}
                    min={1}
                    step={1}
                    type="number"
                    value={draftConcurrencyLimit}
                    onChange={(event) => {
                      const value = event.target.value;
                      // Typed back to what is saved, it is no draft: a
                      // refresh of the saved limit shows through.
                      setDraftConcurrencyLimits((current) => {
                        const next = { ...current };
                        if (value === String(route.concurrency_limit ?? '')) {
                          delete next[key];
                        } else next[key] = value;
                        return next;
                      });
                    }}
                  />
                  <EditBar
                    target={`${route.endpoint_id} concurrency limit`}
                    changeCount={concurrencyLimitChanged ? 1 : 0}
                    onCancel={() => discardConcurrencyLimit(route)}
                    onSave={() => void saveConcurrencyLimit(route)}
                    busy={confirmation.savingKey === `${route.endpoint_id} concurrency limit`}
                    held={confirmation.busy}
                    error={concurrencyErrors[key] ?? null}
                    inPlace
                  />
                </div>
              ) : route.route_type === 'quota' ? (
                <RouteQuotaCell route={route} />
              ) : (
                <div>{routeLimitLabel(route)}</div>
              )
            ) : (
              <div className="space-y-2">
                <div className="text-[11px] leading-4 text-gray-500">
                  Catalog {formatWeight(yamlWeight)} · Effective {formatWeight(effectiveWeight)}
                </div>
                <div>
                  <div className="flex flex-wrap items-center gap-1.5">
                    <input
                      aria-label={`Runtime weight for ${route.endpoint_id}`}
                      aria-invalid={draftWeightInvalid || undefined}
                      className={`h-8 w-20 rounded-md border bg-white px-2 text-right text-[13px] tabular-nums text-gray-900 focus:border-gray-400 focus:outline-none ${
                        draftWeightInvalid
                          ? 'border-red-400'
                          : weightChanged
                            ? 'border-amber-400'
                            : 'border-gray-300'
                      }`}
                      disabled={confirmation.busy}
                      min={0}
                      step={0.1}
                      type="number"
                      value={draftWeight}
                      onChange={(event) => {
                        const value = event.target.value;
                        // Typed back to the effective weight, it is no
                        // draft: a refresh (a Reset, say) shows through.
                        setDraftWeights((current) => {
                          const next = { ...current };
                          if (value === formatWeight(effectiveWeight)) {
                            delete next[weightKey];
                          } else next[weightKey] = value;
                          return next;
                        });
                      }}
                    />
                    {hasWeightOverride ? (
                      // The reset replaces the weight this row's draft
                      // was typed against, so it waits for the draft.
                      <button
                        aria-label={`Clear ${route.endpoint_id} weight override`}
                        type="button"
                        disabled={confirmation.busy || weightChanged}
                        title={weightChanged ? HELD_FOR_DRAFTS : undefined}
                        onClick={() => void resetWeight(route)}
                        className="h-8 rounded-md border border-gray-300 px-2 text-[12px] font-medium text-gray-600 disabled:opacity-50"
                      >
                        {isSavingWeight ? 'Resetting…' : 'Reset'}
                      </button>
                    ) : null}
                  </div>
                  {draftWeightInvalid && (
                    <p className="mt-1 text-[11px] text-red-600">Enter a non-negative number.</p>
                  )}
                </div>
                {isOffloadRoute && (
                  // The weight still decides whether routing may use the
                  // route at all (0 turns the offload off), but not how
                  // much ordinary traffic it gets: none.
                  <div className="text-[11px] leading-4 text-violet-700">
                    Offload route: gets no ordinary traffic
                  </div>
                )}
              </div>
            )}
          </div>
        )}
        <div>
          <div className="text-[11px] font-semibold uppercase tracking-wide text-gray-500 lg:hidden">
            Status
          </div>
          <div className="flex flex-wrap gap-1">
            {(routeRemoved || routeDisabled) && (
              <span
                className={
                  routeRemoved
                    ? 'inline-flex rounded bg-red-50 px-1.5 py-0.5 text-[11px] font-medium text-red-700'
                    : 'inline-flex rounded bg-gray-100 px-1.5 py-0.5 text-[11px] font-medium text-gray-600'
                }
                title={inactiveRouteTitle(route, options.metricColumn === 'weight')}
              >
                {routeRemoved ? 'Deleted' : 'Disabled'}
              </span>
            )}
            <span
              className={
                overrideNotApplied(route)
                  ? 'inline-flex rounded bg-red-50 px-1.5 py-0.5 text-[11px] font-medium text-red-700'
                  : route.source === 'override'
                    ? 'inline-flex rounded bg-amber-50 px-1.5 py-0.5 text-[11px] font-medium text-amber-700'
                    : route.source === 'runtime'
                      ? 'inline-flex rounded bg-blue-50 px-1.5 py-0.5 text-[11px] font-medium text-blue-700'
                      : 'inline-flex rounded bg-gray-100 px-1.5 py-0.5 text-[11px] font-medium text-gray-600'
              }
              title={
                !routeRemoved && overrideNotApplied(route)
                  ? 'The saved override failed to apply at startup, so the config default shown here is serving. Edit the route or reset its config.'
                  : undefined
              }
            >
              {sourceLabel(route)}
            </span>
            {isOffloadRoute && selectedOffload && (
              <span
                className={
                  selectedOffload.active
                    ? 'inline-flex rounded bg-violet-50 px-1.5 py-0.5 text-[11px] font-medium text-violet-700'
                    : 'inline-flex rounded bg-amber-50 px-1.5 py-0.5 text-[11px] font-medium text-amber-700'
                }
                title={
                  selectedOffload.active
                    ? `Takes requests that waited ${selectedOffload.wait_seconds}s for a slot or a first token, and serves as the last resort`
                    : (selectedOffload.inactive_reason ?? undefined)
                }
                data-testid={`offload-badge-${route.route_id}`}
              >
                Offload
              </span>
            )}
            {(route.batch_allowed || route.batch_allowed_choice === false) && (
              <span
                className={
                  route.batch_allowed
                    ? 'inline-flex rounded bg-emerald-50 px-1.5 py-0.5 text-[11px] font-medium text-emerald-700'
                    : 'inline-flex rounded bg-gray-100 px-1.5 py-0.5 text-[11px] font-medium text-gray-600'
                }
                title={batchTitle(route)}
                data-testid={`batch-badge-${route.route_id}`}
              >
                {route.batch_allowed ? 'Batch' : 'No batch'}
              </span>
            )}
            {route.capabilities_overridden && route.capabilities_baseline && (
              <span
                className="inline-flex rounded bg-amber-50 px-1.5 py-0.5 text-[11px] font-medium text-amber-700"
                title={`Set in the console. ${capabilityDefaultsLabel(route)}: ${describeCapabilities(route.capabilities_baseline)}`}
              >
                Capabilities edited
              </span>
            )}
          </div>
        </div>
        <div className="flex flex-wrap items-center justify-end gap-x-1 gap-y-1 justify-self-end lg:justify-self-stretch">
          {routeRemoved ? (
            <button
              type="button"
              onClick={() => void restoreRoute(route)}
              disabled={confirmation.busy}
              className="inline-flex min-h-8 items-center rounded-md px-2 text-[12px] font-medium text-gray-900 hover:bg-gray-100 disabled:opacity-50"
            >
              {deletingKey === key ? 'Restoring…' : 'Restore'}
            </button>
          ) : (
            <>
              {route.source === 'override' && (
                <button
                  type="button"
                  onClick={() => confirmResetYaml(route)}
                  disabled={confirmation.busy}
                  className="inline-flex min-h-8 items-center rounded-md px-2 text-[12px] font-medium text-amber-700 hover:bg-amber-50 disabled:opacity-50"
                >
                  {resettingKey === key ? 'Resetting...' : 'Reset config'}
                </button>
              )}
              <button
                type="button"
                onClick={() => {
                  setEditingRoute(route);
                  setRouteEditError(null);
                  setAddingRoute(false);
                  setCreatingModel(false);
                }}
                disabled={confirmation.busy}
                className="inline-flex min-h-8 items-center rounded-md px-2 text-[12px] font-medium text-gray-900 hover:bg-gray-100 disabled:opacity-50"
              >
                Edit
              </button>
              <button
                type="button"
                onClick={() => setRouteBatch(route, !route.batch_allowed)}
                disabled={confirmation.busy}
                title={batchTitle(route)}
                aria-label={`${route.batch_allowed ? 'Stop' : 'Allow'} batch work on ${route.route_id}`}
                className="inline-flex min-h-8 items-center rounded-md px-2 text-[12px] font-medium text-gray-900 hover:bg-gray-100 disabled:opacity-50"
              >
                {batchKey === key ? 'Saving…' : route.batch_allowed ? 'Stop batch' : 'Allow batch'}
              </button>
              {route.batch_allowed_choice != null && (
                <button
                  type="button"
                  onClick={() => setRouteBatch(route, null)}
                  disabled={confirmation.busy}
                  title={`Follow the route's locality: ${
                    route.batch_allowed_default
                      ? "it is one of the gateway's own servers, so batch work may use it"
                      : "it is not one of the gateway's own servers, so batch work may not use it"
                  }.`}
                  aria-label={`Batch default for ${route.route_id}`}
                  className="inline-flex min-h-8 items-center rounded-md px-2 text-[12px] font-medium text-gray-500 hover:bg-gray-100 disabled:opacity-50"
                >
                  Batch default
                </button>
              )}
              {canDisableRoute && (
                <button
                  type="button"
                  onClick={() => void setRouteDisabled(route, true)}
                  disabled={confirmation.busy}
                  className="inline-flex min-h-8 items-center rounded-md px-2 text-[12px] font-medium text-red-700 hover:bg-red-50 disabled:opacity-50"
                >
                  {isToggling ? 'Disabling...' : 'Disable'}
                </button>
              )}
              {canEnableRoute && (
                <button
                  type="button"
                  onClick={() => void setRouteDisabled(route, false)}
                  disabled={confirmation.busy}
                  className="inline-flex min-h-8 items-center rounded-md px-2 text-[12px] font-medium text-gray-900 hover:bg-gray-100 disabled:opacity-50"
                >
                  {isToggling ? 'Enabling...' : 'Enable'}
                </button>
              )}
              <button
                type="button"
                onClick={() => confirmDeleteRoute(route)}
                disabled={confirmation.busy}
                className="inline-flex min-h-8 items-center rounded-md px-2 text-[12px] font-medium text-red-700 hover:bg-red-50 disabled:opacity-50"
              >
                {deletingKey === key ? 'Deleting…' : 'Delete'}
              </button>
            </>
          )}
        </div>
      </div>
    );
  };

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <label className="text-[12px] font-medium text-gray-500" htmlFor="provider-route-model">
            Selected model
          </label>
          <Select
            id="provider-route-model"
            value={selectedModel}
            onValueChange={(next) => {
              setSelectedModel(next);
              setUnlistedModel(null);
              resetInlineDrafts();
              setEditingRoute(null);
              setAddingRoute(false);
              setCreatingModel(false);
            }}
            options={models.map((model) => ({ value: model, label: model }))}
            placeholder={models.length === 0 ? '(no models loaded)' : 'Choose a model'}
            searchable
            searchPlaceholder="Search models…"
            emptyText="No models match"
            // Unsaved weight, policy, limit, capability or offload drafts
            // belong to this model; save or discard them before switching.
            disabled={modelLocked}
            title={modelLocked ? HELD_FOR_DRAFTS : undefined}
            size="lg"
            className="mt-1 w-full min-w-[240px] max-w-sm"
          />
        </div>
        <div className="flex flex-wrap items-end gap-2">
          {loading && (
            <span className="h-4 w-4 animate-spin rounded-full border-2 border-gray-200 border-t-gray-900" />
          )}
          <div>
            <label
              className="text-[12px] font-medium text-gray-500"
              htmlFor="provider-route-strategy"
            >
              Routing policy
            </label>
            <Select
              id="provider-route-strategy"
              value={draftStrategy ?? strategy}
              // A draft only; Save changes writes it.
              onValueChange={(next) => {
                if (catalogRouter || !isSwitchableRouteStrategy(next)) return;
                if (next !== 'nimbus') setCloudDraft(null);
                setDraftStrategy(next === strategy ? null : next);
                setStrategyError(null);
              }}
              // Held while another routing draft is unsaved, since a switch would
              // drop it. A policy chosen first stays changeable; its Save waits.
              // An unknown catalog-set router is never switched from here.
              disabled={
                !selectedModel ||
                loading ||
                confirmation.busy ||
                editingEngine ||
                !!cloudDraft ||
                catalogRouter !== null ||
                (!strategyChanged && policyHeld)
              }
              title={
                catalogRouter
                  ? catalogRouterHeld(catalogRouter)
                  : cloudDraft || editingEngine || (!strategyChanged && policyHeld)
                    ? HELD_FOR_DRAFTS
                    : undefined
              }
              options={
                catalogRouter
                  ? [{ value: catalogRouter, label: `${catalogRouter} (catalog)` }]
                  : [
                      { value: 'nimbus', label: 'Nimbus' },
                      { value: 'routewise', label: STRATEGY_LABELS.routewise },
                      { value: 'fixed', label: STRATEGY_LABELS.fixed },
                    ]
              }
              size="lg"
              className={`mt-1 ${catalogRouter ? 'w-44' : 'w-32'} font-medium ${
                strategyChanged ? '!border-amber-400' : ''
              }`}
            />
          </div>
          {!showNimbus && (
            <button
              type="button"
              onClick={openAddForm}
              disabled={
                !selectedModel || loading || providerOptions.length === 0 || confirmation.busy
              }
              className="inline-flex h-9 items-center rounded-lg border border-gray-900 bg-gray-900 px-3 text-[13px] font-medium text-white hover:bg-gray-700 disabled:cursor-not-allowed disabled:opacity-40"
            >
              Add provider
            </button>
          )}
          <button
            type="button"
            onClick={openCreateModelForm}
            disabled={loading || providerOptions.length === 0 || modelLocked}
            title={modelLocked ? HELD_FOR_DRAFTS : undefined}
            className="inline-flex h-9 items-center rounded-lg border border-gray-200 bg-white px-3 text-[13px] font-medium text-gray-700 hover:bg-gray-50 disabled:cursor-not-allowed disabled:opacity-40"
          >
            Create model
          </button>
        </div>
      </div>

      {unlistedModel ? (
        <p
          role="status"
          className="rounded-lg bg-amber-50 px-3 py-2 text-[12px] text-amber-800 [overflow-wrap:anywhere]"
        >
          No routes are listed for {unlistedModel}. A model added to the model catalog is listed
          here once the gateway has restarted.
        </p>
      ) : null}

      {selectedModel ? (
        <EditBar
          target={`${selectedModel} routing policy`}
          changeCount={strategyChanged ? 1 : 0}
          onCancel={discardStrategy}
          onSave={() => void saveStrategy()}
          // Several bars can be up at once; only the one being saved reads "Saving…",
          // and the others wait for it.
          busy={confirmation.savingKey === `${selectedModel} routing policy`}
          held={confirmation.busy || editingEngine}
          error={strategyError}
          // A weight, limit or panel draft made after the policy was chosen
          // would be dropped by the switch.
          blocked={
            strategyChanged && policyHeld ? 'Save or discard the other unsaved changes first' : null
          }
          inPlace
        />
      ) : null}

      {showOffloadPanel && (
        <OffloadRoutePanel
          modelId={selectedModel}
          routes={selectedRoutes}
          offload={selectedOffload}
          queue={offloadQueue}
          editable={isFixed}
          loadError={offloadLoadError}
          routeLabel={(route) =>
            `${routeTargetLabel(route, providerSelectBaseOptions, openRouterSelectOptions)} (${
              route.endpoint_id
            })`
          }
          onChange={onOffloadChange}
          onEditingChange={onOffloadEditingChange}
        />
      )}

      {isRoutewise && (
        <RoutewiseDecisionsPanel modelId={selectedModel} quotaRoutes={selectedQuotaRoutes} />
      )}

      {!isRoutewise && !isNimbus && selectedRoutes.length > 0 && (
        <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
          <p className="text-[12px] text-gray-500" data-testid="route-weights-note">
            {catalogRouter
              ? catalogRouterNote(catalogRouter, selectedModel)
              : `Fixed weights decide each route's share of ${selectedModel}'s requests.`}
          </p>
        </div>
      )}

      {loading && routes.length === 0 ? (
        <div className="flex justify-center py-24">
          <span className="h-5 w-5 animate-spin rounded-full border-2 border-gray-200 border-t-gray-900" />
        </div>
      ) : selectedRoutes.length === 0 && !showNimbus ? (
        <div className="py-24 text-center">
          <p className="text-[13px] text-gray-500">No provider routes available.</p>
        </div>
      ) : showNimbus ? (
        <div className="space-y-4">
          <section
            data-testid="nimbus-local-card"
            className={`overflow-hidden rounded-lg border bg-white text-[13px] ${
              nimbusLocalChanged ? 'border-gray-400 shadow-sm' : 'border-gray-200'
            }`}
          >
            <NimbusLocalEngines
              key={selectedModel}
              modelId={selectedModel}
              query={nimbus}
              strategy={isSwitchableRouteStrategy(strategy) ? strategy : 'fixed'}
              writes={confirmation}
              onRefresh={refreshEngines}
              onEditingChange={setEditingEngine}
              staticCount={nimbusLocalRoutes.length}
            />
            {nimbusLocalRoutes.length > 0 && (
              <>
                <div
                  className={`hidden ${nimbusLocalGridColumns} gap-3 bg-gray-50 px-4 py-2 text-[12px] font-semibold uppercase tracking-wide text-gray-500 lg:grid`}
                >
                  <div>Target</div>
                  <div>API key</div>
                  {nimbusShowLocalWeights && <div>Weight</div>}
                  <div>Status</div>
                  <div className="text-right">Actions</div>
                </div>
                <div className="divide-y divide-gray-100">
                  {nimbusLocalRoutes.map((route) =>
                    renderRouteRow(route, {
                      columns: nimbusLocalGridColumns,
                      showCandidate: false,
                      metricColumn: nimbusShowLocalWeights ? 'weight' : 'none',
                    }),
                  )}
                </div>
              </>
            )}
            {isNimbus && (
              <DecisionDisclosure
                key={`nimbus-decisions-${selectedModel}`}
                title="Nimbus decisions"
              >
                <NimbusDecisionsPanel modelId={selectedModel} />
              </DecisionDisclosure>
            )}
          </section>

          {nimbusUsesRoutewise && nimbusShowLocalWeights && (
            <EditBar
              target={`${selectedModel} weights`}
              changeCount={weightChanges.length}
              onCancel={discardWeights}
              onSave={() => void saveWeights()}
              busy={confirmation.savingKey === `${selectedModel} weights`}
              held={confirmation.busy}
              error={weightsError}
              sticky
              inPlace
            />
          )}

          <section
            data-testid="nimbus-remote-card"
            className={`overflow-hidden rounded-lg border bg-white text-[13px] ${
              nimbusRemoteChanged ? 'border-gray-400 shadow-sm' : 'border-gray-200'
            }`}
          >
            <div className="flex flex-wrap items-center justify-between gap-2 border-b border-gray-100 px-4 py-3">
              <div className="flex items-center gap-2">
                <h3 className="text-[14px] font-semibold text-gray-900">Remote</h3>
                {(!configuringNimbus || !cloud) && (
                  <span className="inline-flex rounded bg-gray-100 px-1.5 py-0.5 text-[11px] font-medium text-gray-700">
                    {usesRoutewise ? 'RouteWise' : 'Fixed'}
                  </span>
                )}
              </div>
              <button
                type="button"
                onClick={openAddForm}
                disabled={
                  !selectedModel || loading || providerOptions.length === 0 || confirmation.busy
                }
                className="rounded-lg border border-gray-900 bg-gray-900 px-3 py-1.5 text-[12px] font-medium text-white hover:bg-gray-700 disabled:cursor-not-allowed disabled:opacity-40"
              >
                Add provider
              </button>
            </div>
            {configuringNimbus && cloud && (
              <NimbusRemoteSettings
                value={cloud}
                disabled={editingEngine || confirmation.busy || nimbus.isError}
                onChange={(draft) => {
                  setCloudDraft(draft);
                  setStrategyError(null);
                }}
              />
            )}
            {nimbusRemoteRoutes.length === 0 ? (
              <div className="px-4 py-6 text-center text-[13px] text-gray-400">
                No remote providers configured.
              </div>
            ) : (
              <>
                <div
                  className={`hidden ${gridColumns} gap-3 bg-gray-50 px-4 py-2 text-[12px] font-semibold uppercase tracking-wide text-gray-500 lg:grid`}
                >
                  <div>Candidate</div>
                  <div>Target</div>
                  <div>API key</div>
                  <div>{usesRoutewise ? 'Limit' : 'Weight'}</div>
                  <div>Status</div>
                  <div className="text-right">Actions</div>
                </div>
                <div className="divide-y divide-gray-100">
                  {nimbusRemoteRoutes.map((route) =>
                    renderRouteRow(route, {
                      columns: gridColumns,
                      showCandidate: true,
                      metricColumn: usesRoutewise ? 'limit' : 'weight',
                    }),
                  )}
                </div>
              </>
            )}

            {nimbusUsesRoutewise && (
              <DecisionDisclosure
                key={`routewise-decisions-${selectedModel}`}
                title="RouteWise decisions"
              >
                <RoutewiseDecisionsPanel
                  modelId={selectedModel}
                  quotaRoutes={selectedQuotaRoutes}
                  embedded
                />
              </DecisionDisclosure>
            )}
          </section>
        </div>
      ) : (
        <div
          className={`overflow-hidden rounded-lg border bg-white text-[13px] ${
            weightsChanged || limitsChanged ? 'border-gray-400 shadow-sm' : 'border-gray-200'
          }`}
        >
          <div
            className={`hidden ${gridColumns} gap-3 rounded-t-lg bg-gray-50 px-4 py-2 text-[12px] font-semibold uppercase tracking-wide text-gray-500 lg:grid`}
          >
            <div>Candidate</div>
            <div>Target</div>
            <div>API key</div>
            <div>{isRoutewise ? 'Limit' : 'Weight'}</div>
            <div>Status</div>
            <div className="text-right">Actions</div>
          </div>
          <div className="divide-y divide-gray-100">
            {selectedRoutes.map((route) =>
              renderRouteRow(route, {
                columns: gridColumns,
                showCandidate: true,
                metricColumn: isRoutewise ? 'limit' : 'weight',
              }),
            )}
          </div>
        </div>
      )}

      {!usesRoutewise && (
        <EditBar
          target={`${selectedModel} weights`}
          changeCount={weightChanges.length}
          onCancel={discardWeights}
          onSave={() => void saveWeights()}
          busy={confirmation.savingKey === `${selectedModel} weights`}
          held={confirmation.busy}
          error={weightsError}
          sticky
          inPlace
        />
      )}

      {createFormOpen && (
        <div className="fixed inset-0 !m-0 z-50 overflow-y-auto bg-black/50 px-4 py-8">
          <div
            role="dialog"
            aria-modal="true"
            aria-labelledby="create-provider-route-title"
            className="mx-auto w-full max-w-5xl rounded-lg border border-gray-200 bg-white p-4 shadow-xl"
          >
            <form onSubmit={(event) => void onCreateSubmit(event)}>
              <div className="mb-4 flex items-start justify-between gap-3">
                <div>
                  <h3
                    id="create-provider-route-title"
                    className="text-[14px] font-semibold text-gray-900"
                  >
                    {creatingModel ? 'Create model' : 'Add provider route'}
                  </h3>
                  {creatingModel ? (
                    <p className="mt-1 text-[12px] text-gray-500">New runtime model</p>
                  ) : (
                    <p className="mt-1 font-mono text-[12px] text-gray-500">{selectedModel}</p>
                  )}
                </div>
                <button
                  type="button"
                  onClick={closeCreateForm}
                  disabled={confirmation.busy}
                  className="inline-flex min-h-8 items-center rounded-md px-2 text-[12px] text-gray-500 hover:bg-gray-100 disabled:opacity-40"
                >
                  Close
                </button>
              </div>

              {creatingModel && (
                <div className="mb-3 grid gap-3 sm:grid-cols-3">
                  <div>
                    <label className="text-[12px] font-medium text-gray-500" htmlFor="new-model-id">
                      Model ID
                    </label>
                    <input
                      id="new-model-id"
                      type="text"
                      value={newModelId}
                      onChange={(event) => {
                        setNewModelId(event.target.value);
                        setVerifiedCreateSignature(null);
                      }}
                      className="mt-1 w-full rounded-lg border border-gray-200 bg-white px-3 py-2 font-mono text-[13px] focus:border-gray-400 focus:outline-none"
                      placeholder="deepseek-v4-flash"
                      required
                      disabled={confirmation.busy}
                    />
                    {!newModelIdAvailable && (
                      <p className="mt-1 text-[11px] leading-5 text-red-600">
                        A model with this ID already exists.
                      </p>
                    )}
                  </div>
                  <div>
                    <label
                      className="text-[12px] font-medium text-gray-500"
                      htmlFor="new-model-strategy"
                    >
                      Initial routing policy
                    </label>
                    <Select<ProviderRouteStrategy>
                      id="new-model-strategy"
                      value={newModelStrategy}
                      onValueChange={(next) => {
                        setNewModelStrategy(next);
                        setVerifiedCreateSignature(null);
                      }}
                      options={[
                        { value: 'fixed', label: STRATEGY_LABELS.fixed },
                        { value: 'routewise', label: STRATEGY_LABELS.routewise },
                      ]}
                      size="lg"
                      className="mt-1 w-full"
                      disabled={confirmation.busy}
                    />
                  </div>
                  <div>
                    <label
                      className="text-[12px] font-medium text-gray-500"
                      htmlFor="new-model-required-role"
                    >
                      Visibility
                    </label>
                    <Select<Role>
                      id="new-model-required-role"
                      value={newModelRequiredRole}
                      onValueChange={(next) => {
                        setNewModelRequiredRole(next);
                        setVerifiedCreateSignature(null);
                      }}
                      options={MODEL_ROLE_OPTIONS}
                      size="lg"
                      className="mt-1 w-full"
                      disabled={confirmation.busy}
                    />
                  </div>
                </div>
              )}

              {creatingModel && (
                <div className="mb-3 grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
                  <div>
                    <label
                      className="text-[12px] font-medium text-gray-500"
                      htmlFor="new-model-pricing-prompt"
                    >
                      Prompt {money.symbol}/M
                    </label>
                    <input
                      id="new-model-pricing-prompt"
                      type="number"
                      min="0"
                      step="0.000001"
                      value={createForm.pricingPrompt}
                      onChange={(event) => {
                        setCreateForm((current) => ({
                          ...current,
                          pricingPrompt: event.target.value,
                        }));
                        setVerifiedCreateSignature(null);
                      }}
                      className="mt-1 w-full rounded-lg border border-gray-200 bg-white px-3 py-2 text-[13px] focus:border-gray-400 focus:outline-none"
                      required
                      disabled={confirmation.busy}
                    />
                  </div>
                  <div>
                    <label
                      className="text-[12px] font-medium text-gray-500"
                      htmlFor="new-model-pricing-completion"
                    >
                      Completion {money.symbol}/M
                    </label>
                    <input
                      id="new-model-pricing-completion"
                      type="number"
                      min="0"
                      step="0.000001"
                      value={createForm.pricingCompletion}
                      onChange={(event) => {
                        setCreateForm((current) => ({
                          ...current,
                          pricingCompletion: event.target.value,
                        }));
                        setVerifiedCreateSignature(null);
                      }}
                      className="mt-1 w-full rounded-lg border border-gray-200 bg-white px-3 py-2 text-[13px] focus:border-gray-400 focus:outline-none"
                      required
                      disabled={confirmation.busy}
                    />
                  </div>
                  <div>
                    <label
                      className="text-[12px] font-medium text-gray-500"
                      htmlFor="new-model-pricing-cache-read"
                    >
                      Cache read {money.symbol}/M
                    </label>
                    <input
                      id="new-model-pricing-cache-read"
                      type="number"
                      min="0"
                      step="0.000001"
                      value={createForm.pricingCacheReads}
                      onChange={(event) => {
                        setCreateForm((current) => ({
                          ...current,
                          pricingCacheReads: event.target.value,
                        }));
                        setVerifiedCreateSignature(null);
                      }}
                      className="mt-1 w-full rounded-lg border border-gray-200 bg-white px-3 py-2 text-[13px] focus:border-gray-400 focus:outline-none"
                      disabled={confirmation.busy}
                    />
                  </div>
                  <div>
                    <label
                      className="text-[12px] font-medium text-gray-500"
                      htmlFor="new-model-pricing-cache-write"
                    >
                      Cache write {money.symbol}/M
                    </label>
                    <input
                      id="new-model-pricing-cache-write"
                      type="number"
                      min="0"
                      step="0.000001"
                      value={createForm.pricingCacheWrites}
                      onChange={(event) => {
                        setCreateForm((current) => ({
                          ...current,
                          pricingCacheWrites: event.target.value,
                        }));
                        setVerifiedCreateSignature(null);
                      }}
                      className="mt-1 w-full rounded-lg border border-gray-200 bg-white px-3 py-2 text-[13px] focus:border-gray-400 focus:outline-none"
                      disabled={confirmation.busy}
                    />
                  </div>
                </div>
              )}

              <div className="mb-3">
                <RouteCapabilityFields
                  idPrefix="new-model"
                  draft={createForm}
                  reading={createCapabilityReading}
                  onChange={(change) => {
                    setCreateForm((current) => ({ ...current, ...change }));
                    setVerifiedCreateSignature(null);
                  }}
                  help={
                    creatingModel
                      ? "Take these from the provider's model page. Requests follow them: tool definitions are dropped without tool calling, max_tokens is capped at the max output, and images reach the model only if it accepts them."
                      : "This route's own values, started from the model's first route. Providers can serve the same model with a smaller window or without images or tools; set what this one serves."
                  }
                  disabled={confirmation.busy}
                  effort={{
                    mappable: true,
                    modelLevels: createTargetRoutes[0]?.model_reasoning_efforts_published,
                    coverage: createTargetRoutes[0]?.model_reasoning_coverage,
                    draftLocal: createForm.deploymentType === 'self_hosted',
                    defaultMap: selectedEffortPreset?.reasoning_effort_map,
                    presetLabel: selectedEffortPreset?.label,
                    onRestore:
                      createForm.effortRows.length > 0
                        ? () => {
                            setCreateForm((current) => ({ ...current, effortRows: [] }));
                            setVerifiedCreateSignature(null);
                          }
                        : undefined,
                  }}
                />
              </div>

              <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
                <div>
                  <label className="text-[12px] font-medium text-gray-500" htmlFor="new-route-type">
                    Route type
                  </label>
                  {createRouteTypeOptions.length > 1 ? (
                    <Select<ProviderRouteType>
                      id="new-route-type"
                      value={createForm.routeType}
                      onValueChange={onCreateRouteTypeChange}
                      options={createRouteTypeOptions}
                      size="lg"
                      className="mt-1 w-full"
                      disabled={confirmation.busy}
                    />
                  ) : (
                    // Fixed routing takes on_demand routes only: nothing to choose.
                    <>
                      <output
                        id="new-route-type"
                        aria-describedby="new-route-type-help"
                        className="mt-1 flex h-9 items-center rounded-lg border border-gray-200 bg-gray-50 px-3 text-[13px] text-gray-900"
                      >
                        {ROUTE_TYPE_LABELS[createForm.routeType]}
                      </output>
                      <p id="new-route-type-help" className="text-[11px] leading-5 text-gray-500">
                        {isNimbus && !creatingModel
                          ? 'Quota and concurrency routes require the Remote router to use RouteWise.'
                          : 'Quota and concurrency routes require the routewise routing policy.'}
                      </p>
                    </>
                  )}
                </div>
                <div>
                  <label
                    className="text-[12px] font-medium text-gray-500"
                    htmlFor="new-route-provider"
                  >
                    Provider
                  </label>
                  <Select
                    id="new-route-provider"
                    value={createForm.upstreamProvider}
                    onValueChange={onCreateProviderChange}
                    options={createProviderOptions.map((option) => ({
                      value: option.provider,
                      label: option.label,
                    }))}
                    placeholder={
                      createProviderOptions.length === 0
                        ? noProviderOptionLabel(createForm.routeType)
                        : 'Choose a provider'
                    }
                    searchPlaceholder="Search providers…"
                    aria-required
                    size="lg"
                    className="mt-1 w-full"
                    disabled={confirmation.busy}
                  />
                  {createProviderOptions.length === 0 && (
                    <p className="mt-1 text-[11px] leading-5 text-gray-500">
                      {noProviderHelpText(createForm.routeType)}
                    </p>
                  )}
                </div>
                <div>
                  <label
                    className="text-[12px] font-medium text-gray-500"
                    htmlFor="new-route-api-key"
                  >
                    API key
                  </label>
                  <Select
                    id="new-route-api-key"
                    value={createForm.apiKeyId}
                    onValueChange={(apiKeyId) =>
                      setCreateForm((current) => ({ ...current, apiKeyId }))
                    }
                    disabled={createKeysLoading || confirmation.busy}
                    options={[
                      {
                        value: '',
                        label: defaultKeyOptionLabel(createKeyProvider, createServesWithoutKey),
                      },
                      ...createKeyOptions.map((key) => ({
                        value: key.id ?? '',
                        label: `${key.label ? `${key.label} · ` : ''}${key.key_prefix} (${key.source})`,
                      })),
                    ]}
                    size="lg"
                    className="mt-1 w-full"
                  />
                </div>
              </div>

              <div className="mt-3 grid gap-3 sm:grid-cols-2">
                <div>
                  <label className="text-[12px] font-medium text-gray-500" htmlFor="new-route-url">
                    Base URL
                  </label>
                  <input
                    id="new-route-url"
                    type="url"
                    value={createForm.baseUrl}
                    onChange={(event) => {
                      const nextBaseUrl = event.target.value;
                      setCreateForm((current) => ({
                        ...current,
                        baseUrl: nextBaseUrl,
                        deploymentType:
                          !createDeploymentTouched && (creatingModel || !isNimbus)
                            ? inferDeploymentType(nextBaseUrl)
                            : current.deploymentType,
                      }));
                    }}
                    className="mt-1 w-full rounded-lg border border-gray-200 bg-white px-3 py-2 text-[13px] focus:border-gray-400 focus:outline-none"
                    required
                    disabled={confirmation.busy}
                  />
                </div>
                <div>
                  <label
                    className="text-[12px] font-medium text-gray-500"
                    htmlFor="new-route-model-id"
                  >
                    Provider model ID
                  </label>
                  <input
                    id="new-route-model-id"
                    type="text"
                    value={createForm.providerModelId}
                    onChange={(event) =>
                      setCreateForm((current) => ({
                        ...current,
                        providerModelId: event.target.value,
                      }))
                    }
                    className="mt-1 w-full rounded-lg border border-gray-200 bg-white px-3 py-2 font-mono text-[13px] focus:border-gray-400 focus:outline-none"
                    required
                    disabled={confirmation.busy}
                  />
                </div>
              </div>

              {(creatingModel || !isNimbus) && (
                <RouteDeploymentField
                  id="new-route-deployment-type"
                  value={createForm.deploymentType}
                  onChange={(deploymentType) => {
                    setCreateDeploymentTouched(true);
                    setCreateForm((current) => ({ ...current, deploymentType }));
                  }}
                  disabled={confirmation.busy}
                />
              )}

              {createForm.upstreamProvider === 'openrouter' && (
                <div className="mt-3 grid gap-3 sm:grid-cols-2">
                  <div>
                    <div className="flex items-center gap-1.5">
                      <label
                        className="text-[12px] font-medium text-gray-500"
                        htmlFor="new-route-openrouter-routing"
                      >
                        OpenRouter routing
                      </label>
                      {openRouterProvidersLoading && (
                        <span className="h-3 w-3 animate-spin rounded-full border border-gray-200 border-t-gray-700" />
                      )}
                    </div>
                    <Select
                      id="new-route-openrouter-routing"
                      value={openRouterRoutingValue(
                        createForm.openRouterProvider,
                        createForm.openRouterSort,
                      )}
                      onValueChange={(routingValue) => {
                        const openRouterProvider = openRouterProviderFromRoutingValue(routingValue);
                        setCreateForm((current) => ({
                          ...current,
                          openRouterProvider,
                          openRouterSort: openRouterSortFromRoutingValue(routingValue),
                          customOpenRouterProvider:
                            openRouterProvider === OPENROUTER_PROVIDER_CUSTOM
                              ? current.customOpenRouterProvider
                              : '',
                        }));
                      }}
                      options={groupOpenRouterRouting(createOpenRouterRoutingOptions)}
                      searchPlaceholder="Search OpenRouter providers…"
                      size="lg"
                      className="mt-1 w-full"
                      disabled={confirmation.busy}
                    />
                  </div>
                  {createForm.openRouterProvider === OPENROUTER_PROVIDER_CUSTOM && (
                    <div>
                      <label
                        className="text-[12px] font-medium text-gray-500"
                        htmlFor="new-route-custom-openrouter-provider"
                      >
                        Custom OpenRouter provider
                      </label>
                      <input
                        id="new-route-custom-openrouter-provider"
                        type="text"
                        value={createForm.customOpenRouterProvider}
                        onChange={(event) =>
                          setCreateForm((current) => ({
                            ...current,
                            customOpenRouterProvider: event.target.value,
                          }))
                        }
                        className="mt-1 w-full rounded-lg border border-gray-200 bg-white px-3 py-2 font-mono text-[13px] focus:border-gray-400 focus:outline-none"
                        placeholder="provider-slug"
                        required
                        disabled={confirmation.busy}
                      />
                    </div>
                  )}
                </div>
              )}

              {showCreateLimits && (
                <div className="mt-3 grid gap-3 sm:grid-cols-3">
                  {createForm.routeType === 'quota' && (
                    <div>
                      <label
                        className="text-[12px] font-medium text-gray-500"
                        htmlFor="new-route-quota"
                      >
                        Local daily quota
                      </label>
                      <input
                        id="new-route-quota"
                        type="number"
                        min={1}
                        step={1}
                        value={createForm.quotaLimit}
                        onChange={(event) =>
                          setCreateForm((current) => ({
                            ...current,
                            quotaLimit: event.target.value,
                          }))
                        }
                        className="mt-1 w-full rounded-lg border border-gray-200 bg-white px-3 py-2 text-[13px] focus:border-gray-400 focus:outline-none"
                        required
                        disabled={confirmation.busy}
                      />
                    </div>
                  )}
                  {createForm.routeType === 'concurrency' && (
                    <div>
                      <label
                        className="text-[12px] font-medium text-gray-500"
                        htmlFor="new-route-concurrency"
                      >
                        Concurrency limit
                      </label>
                      <input
                        id="new-route-concurrency"
                        type="number"
                        min={1}
                        step={1}
                        value={createForm.concurrencyLimit}
                        onChange={(event) =>
                          setCreateForm((current) => ({
                            ...current,
                            concurrencyLimit: event.target.value,
                          }))
                        }
                        className="mt-1 w-full rounded-lg border border-gray-200 bg-white px-3 py-2 text-[13px] focus:border-gray-400 focus:outline-none"
                        required
                        disabled={confirmation.busy}
                      />
                    </div>
                  )}
                  {showCreateWeight && (
                    <div>
                      <label
                        className="text-[12px] font-medium text-gray-500"
                        htmlFor="new-route-weight"
                      >
                        {isNimbus || catalogRouter ? 'Weight' : 'Fixed weight'}
                      </label>
                      <input
                        id="new-route-weight"
                        type="number"
                        min={0.001}
                        step={0.001}
                        value={createForm.weight}
                        onChange={(event) =>
                          setCreateForm((current) => ({ ...current, weight: event.target.value }))
                        }
                        className="mt-1 w-full rounded-lg border border-gray-200 bg-white px-3 py-2 text-[13px] focus:border-gray-400 focus:outline-none"
                        required
                        disabled={confirmation.busy}
                      />
                    </div>
                  )}
                </div>
              )}

              {createError ? (
                <p
                  className="mt-4 rounded-lg bg-red-50 px-3 py-2 text-[12px] text-red-600 [overflow-wrap:anywhere]"
                  role="alert"
                >
                  {createError}
                </p>
              ) : null}
              <div className="mt-4 flex flex-wrap justify-end gap-2">
                <button
                  type="button"
                  onClick={closeCreateForm}
                  disabled={confirmation.busy}
                  className="rounded-md border border-gray-200 bg-white px-4 py-2 text-[13px] font-medium text-gray-700 transition hover:bg-gray-50 disabled:cursor-not-allowed disabled:opacity-40"
                >
                  Cancel
                </button>
                <button
                  type="button"
                  onClick={onCreateVerify}
                  disabled={verifyingCreateRoute || confirmation.busy || !createFormValid}
                  className={
                    createRouteVerified
                      ? 'rounded-md border border-emerald-600 bg-emerald-600 px-4 py-2 text-[13px] font-medium text-white transition hover:bg-emerald-500 disabled:cursor-not-allowed disabled:opacity-40'
                      : 'rounded-md border border-gray-200 bg-white px-4 py-2 text-[13px] font-medium text-gray-700 transition hover:bg-gray-50 disabled:cursor-not-allowed disabled:opacity-40'
                  }
                >
                  {verifyingCreateRoute
                    ? 'Verifying…'
                    : createRouteVerified
                      ? 'Verified'
                      : 'Verify'}
                </button>
                <button
                  type="submit"
                  disabled={confirmation.busy || !createFormValid}
                  className="rounded-md bg-gray-900 px-4 py-2 text-[13px] font-medium text-white transition hover:bg-gray-700 disabled:cursor-not-allowed disabled:opacity-40"
                >
                  {confirmation.busy
                    ? creatingModel
                      ? 'Creating…'
                      : 'Adding…'
                    : creatingModel
                      ? 'Create'
                      : 'Add'}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}

      {editingRoute && (
        <div className="fixed inset-0 !m-0 z-50 overflow-y-auto bg-black/50 px-4 py-8">
          <div
            role="dialog"
            aria-modal="true"
            aria-labelledby="edit-provider-route-title"
            className="mx-auto w-full max-w-5xl rounded-lg border border-gray-200 bg-white p-4 shadow-xl"
          >
            <form onSubmit={(event) => void onSubmit(event)}>
              <div className="mb-4 flex items-start justify-between gap-3">
                <div>
                  <h3
                    id="edit-provider-route-title"
                    className="text-[14px] font-semibold text-gray-900"
                  >
                    Edit provider route
                  </h3>
                  <p className="mt-1 font-mono text-[12px] text-gray-500">
                    {editingRoute.model_id} / {editingRoute.provider} /{' '}
                    {routeTypeLabel(editingRoute.route_type)}
                  </p>
                </div>
                <button
                  type="button"
                  onClick={closeRouteEdit}
                  disabled={confirmation.busy}
                  className="inline-flex min-h-8 items-center rounded-md px-2 text-[12px] text-gray-500 hover:bg-gray-100 disabled:opacity-40"
                >
                  Close
                </button>
              </div>

              <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
                <div>
                  <label className="text-[12px] font-medium text-gray-500" htmlFor="route-provider">
                    {editingRuntimeRoute ? 'Provider' : 'Override provider'}
                  </label>
                  <Select
                    id="route-provider"
                    value={form.upstreamProvider}
                    onValueChange={onUpstreamProviderChange}
                    options={providerSelectOptions.map((option) => ({
                      value: option.provider,
                      label: option.label,
                    }))}
                    searchPlaceholder="Search providers…"
                    aria-required
                    size="lg"
                    className="mt-1 w-full"
                    disabled={confirmation.busy || editingLeaseRoute}
                  />
                </div>
                <div>
                  <label className="text-[12px] font-medium text-gray-500" htmlFor="route-api-key">
                    API key
                  </label>
                  <Select
                    id="route-api-key"
                    value={form.apiKeyId}
                    onValueChange={(apiKeyId) => setForm((current) => ({ ...current, apiKeyId }))}
                    disabled={keysLoading || confirmation.busy}
                    options={[
                      {
                        value: '',
                        label: defaultKeyOptionLabel(keyProvider, servesWithoutKey),
                      },
                      ...keyOptions.map((key) => ({
                        value: key.id ?? '',
                        label: `${key.label ? `${key.label} · ` : ''}${key.key_prefix} (${key.source})`,
                      })),
                    ]}
                    size="lg"
                    className="mt-1 w-full"
                  />
                </div>
              </div>

              {editingLeaseRoute && (
                <div className="mt-3 rounded-lg bg-gray-50 px-3 py-2 text-[12px] text-gray-600">
                  <span className="font-medium text-gray-900">Nimbus</span> ·{' '}
                  {editingRoute.nimbus_instance_id ? 'Managed instance' : 'External socket'}
                  {!editingRoute.nimbus_instance_id && (
                    <code className="ml-2 break-all">{editingRoute.admission_lease_socket}</code>
                  )}
                  <p className="mt-1">
                    Edit static route bindings in the{' '}
                    <Link href={ROUTING_MODELS_PATH} className="underline">
                      model catalog
                    </Link>
                    .
                  </p>
                </div>
              )}

              <div className="mt-3">
                <label className="text-[12px] font-medium text-gray-500" htmlFor="route-base-url">
                  Base URL
                </label>
                <input
                  id="route-base-url"
                  type="url"
                  value={form.baseUrl}
                  readOnly={editingLeaseRoute}
                  onChange={(event) =>
                    setForm((current) => ({
                      ...current,
                      baseUrl: event.target.value,
                      deploymentType: null,
                    }))
                  }
                  className="mt-1 w-full rounded-lg border border-gray-200 bg-white read-only:bg-gray-50 px-3 py-2 text-[13px] focus:border-gray-400 focus:outline-none"
                  required
                  disabled={confirmation.busy}
                />
              </div>

              <RouteDeploymentField
                id="route-deployment-type"
                value={editDeploymentType}
                onChange={(deploymentType) =>
                  setForm((current) => ({ ...current, deploymentType }))
                }
                disabled={confirmation.busy || editingLeaseRoute}
              />

              <div className="mt-3">
                <label
                  className="text-[12px] font-medium text-gray-500"
                  htmlFor="route-provider-model-id"
                >
                  Provider model ID
                </label>
                <input
                  id="route-provider-model-id"
                  type="text"
                  value={form.providerModelId}
                  readOnly={editingLeaseRoute}
                  onChange={(event) =>
                    setForm((current) => ({ ...current, providerModelId: event.target.value }))
                  }
                  className="mt-1 w-full rounded-lg border border-gray-200 bg-white read-only:bg-gray-50 px-3 py-2 font-mono text-[13px] focus:border-gray-400 focus:outline-none"
                  required
                  disabled={confirmation.busy}
                />
              </div>

              {form.upstreamProvider === 'openrouter' && (
                <div className="mt-3 grid gap-3 sm:grid-cols-2">
                  <div>
                    <div className="flex items-center gap-1.5">
                      <label
                        className="text-[12px] font-medium text-gray-500"
                        htmlFor="route-openrouter-routing"
                      >
                        OpenRouter routing
                      </label>
                      {openRouterProvidersLoading && (
                        <span className="h-3 w-3 animate-spin rounded-full border border-gray-200 border-t-gray-700" />
                      )}
                    </div>
                    <Select
                      id="route-openrouter-routing"
                      value={openRouterRoutingValue(form.openRouterProvider, form.openRouterSort)}
                      onValueChange={(routingValue) => {
                        const openRouterProvider = openRouterProviderFromRoutingValue(routingValue);
                        setForm((current) => ({
                          ...current,
                          openRouterProvider,
                          openRouterSort: openRouterSortFromRoutingValue(routingValue),
                          customOpenRouterProvider:
                            openRouterProvider === OPENROUTER_PROVIDER_CUSTOM
                              ? current.customOpenRouterProvider
                              : '',
                        }));
                      }}
                      options={groupOpenRouterRouting(editOpenRouterRoutingOptions)}
                      searchPlaceholder="Search OpenRouter providers…"
                      size="lg"
                      className="mt-1 w-full"
                      disabled={confirmation.busy}
                    />
                  </div>
                  {form.openRouterProvider === OPENROUTER_PROVIDER_CUSTOM && (
                    <div>
                      <label
                        className="text-[12px] font-medium text-gray-500"
                        htmlFor="route-custom-openrouter-provider"
                      >
                        Custom OpenRouter provider
                      </label>
                      <input
                        id="route-custom-openrouter-provider"
                        type="text"
                        value={form.customOpenRouterProvider}
                        onChange={(event) =>
                          setForm((current) => ({
                            ...current,
                            customOpenRouterProvider: event.target.value,
                          }))
                        }
                        className="mt-1 w-full rounded-lg border border-gray-200 bg-white px-3 py-2 font-mono text-[13px] focus:border-gray-400 focus:outline-none"
                        placeholder="provider-slug"
                        required
                        disabled={confirmation.busy}
                      />
                    </div>
                  )}
                </div>
              )}

              {editsLocalQuota && (
                <div className="mt-3">
                  <label
                    className="text-[12px] font-medium text-gray-500"
                    htmlFor="route-quota-limit"
                  >
                    Local daily quota
                  </label>
                  <input
                    id="route-quota-limit"
                    type="number"
                    min={1}
                    step={1}
                    value={form.quotaLimit}
                    onChange={(event) =>
                      setForm((current) => ({ ...current, quotaLimit: event.target.value }))
                    }
                    className="mt-1 w-full rounded-lg border border-gray-200 bg-white px-3 py-2 text-[13px] focus:border-gray-400 focus:outline-none"
                    required
                    disabled={confirmation.busy}
                  />
                </div>
              )}

              {editsConcurrencyLimit && (
                <div className="mt-3">
                  <label
                    className="text-[12px] font-medium text-gray-500"
                    htmlFor="route-concurrency-limit"
                  >
                    Local concurrency limit
                  </label>
                  <input
                    id="route-concurrency-limit"
                    type="number"
                    min={1}
                    step={1}
                    value={form.concurrencyLimit}
                    onChange={(event) =>
                      setForm((current) => ({
                        ...current,
                        concurrencyLimit: event.target.value,
                      }))
                    }
                    className="mt-1 w-full rounded-lg border border-gray-200 bg-white px-3 py-2 text-[13px] focus:border-gray-400 focus:outline-none"
                    required
                    disabled={confirmation.busy}
                  />
                </div>
              )}

              {editCapabilities && editCapabilityDefaults && (
                <div className="mt-3">
                  <RouteCapabilityFields
                    idPrefix="route-edit"
                    draft={editCapabilityDraft}
                    reading={editCapabilityShownReading}
                    onChange={(change) => {
                      if (change.effortRows) setEffortRestoreChosen(false);
                      setEditCapabilityDraft((current) => ({ ...current, ...change }));
                    }}
                    help="The gateway applies these to requests through this route. They do not change what the upstream model can do."
                    disabled={confirmation.busy}
                    effort={{
                      mappable:
                        Boolean(selectedEffortPreset) ||
                        (editingRoute.reasoning_effort_mappable ?? true),
                      published: editEffortTargetChanged
                        ? (selectedLegacyEffort?.reasoning_efforts_published ?? null)
                        : (editingRoute.reasoning_efforts_published ?? null),
                      modelLevels: editingRoute.model_reasoning_efforts_published,
                      coverage: editingRoute.model_reasoning_coverage,
                      original: editingRoute,
                      draftLocal: editDeploymentType === 'self_hosted',
                      defaultMap: editCapabilityDefaults.reasoning_effort_map,
                      presetLabel:
                        editEffortTargetChanged && !hasConfiguredEffortDefault
                          ? selectedEffortPreset?.label
                          : editingRoute.reasoning_effort_preset_label,
                      source:
                        !editEffortMap && selectedLegacyEffort
                          ? 'configured'
                          : sameEffortMap(editEffortMap, editCapabilities?.reasoning_effort_map)
                            ? editingRoute.reasoning_effort_source
                            : undefined,
                      onRestore:
                        !effortRestoreChosen &&
                        (editingRoute.reasoning_effort_source === 'override' ||
                          (editCapabilityDraft.effortRows.length > 0 &&
                            !sameEffortMap(editEffortMap, editCapabilities.reasoning_effort_map)))
                          ? () => {
                              setEditCapabilityDraft((current) => ({ ...current, effortRows: [] }));
                              setEffortRestoreChosen(
                                editingRoute.reasoning_effort_source === 'override',
                              );
                            }
                          : undefined,
                    }}
                  />
                  {!editCapabilitiesEdited && editCapabilityReading.payload === null && (
                    <p className="mt-1 text-[11px] leading-5 text-amber-700">
                      The values in use do not pass this form&apos;s checks. They stay as they are
                      unless you change them.
                    </p>
                  )}
                  <div className="mt-1 flex flex-wrap items-center gap-x-2 text-[11px] leading-5 text-gray-500">
                    <span>
                      {capabilityDefaultsLabel(editingRoute)}:{' '}
                      {describeCapabilities(editCapabilityDefaults)}
                    </span>
                    {(!editCapabilityDraftIsDefaults ||
                      (editCapabilitiesOverridden && !capabilityRestoreChosen)) && (
                      <button
                        type="button"
                        onClick={restoreCapabilityDefaults}
                        disabled={confirmation.busy}
                        className="rounded px-1 font-medium text-gray-900 hover:bg-gray-100 disabled:opacity-50"
                      >
                        Restore defaults
                      </button>
                    )}
                  </div>
                </div>
              )}

              <EditBar
                target={`${editingRoute.model_id} / ${editingRoute.provider}`}
                changeCount={editChangeCount}
                onCancel={closeRouteEdit}
                leading={
                  <button
                    type="button"
                    onClick={onVerify}
                    disabled={
                      verifyingKey === routeKey(editingRoute) || confirmation.busy || !editFormValid
                    }
                    className={
                      editRouteVerified
                        ? 'rounded-md border border-emerald-600 bg-emerald-600 px-4 py-2 text-[13px] font-medium text-white transition hover:bg-emerald-500 disabled:cursor-not-allowed disabled:opacity-40'
                        : 'rounded-md border border-gray-200 bg-white px-4 py-2 text-[13px] font-medium text-gray-700 transition hover:bg-gray-50 disabled:cursor-not-allowed disabled:opacity-40'
                    }
                  >
                    {verifyingKey === routeKey(editingRoute)
                      ? 'Verifying…'
                      : editRouteVerified
                        ? 'Verified'
                        : 'Verify'}
                  </button>
                }
                busy={confirmation.busy}
                error={routeEditError}
                blocked={editCapabilitiesInvalid ? CAPABILITY_FIELDS_INVALID : null}
                submit
              />
            </form>
          </div>
        </div>
      )}

      {/* Last, so it stacks over the dialog whose action it confirms. */}
      {confirmation.dialog}
    </div>
  );
}
