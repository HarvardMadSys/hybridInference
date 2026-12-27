import { describe, expect, it } from 'vitest';

import type {
  OpenRouterProviderOption,
  ProviderRoute,
  ProviderRouteOption,
  RouteCapabilities,
  RuntimeModelCapabilities,
} from '@/lib/api/admin';
import { APIError } from '@/lib/utils/errors';

import {
  EMPTY_CREATE_ROUTE_FORM,
  OPENROUTER_AUTO_OPTION,
  OPENROUTER_CUSTOM_OPTION,
  OPENROUTER_PROVIDER_CUSTOM,
  asksForConfirmation,
  batchTitle,
  canEditConcurrencyLimit,
  canonicalEndpointUrl,
  catalogRouterHeld,
  catalogRouterNote,
  createProviderOptionsFor,
  customOpenRouterProviderValid,
  defaultKeyOptionLabel,
  defaultProviderModelIdFor,
  effortMapToSend,
  ensureOpenRouterProviderOption,
  formSignature,
  formatRouteQuotaValue,
  formatWeight,
  groupOpenRouterRouting,
  inactiveRouteTitle,
  isOpenRouterOption,
  isSwitchableRouteStrategy,
  keyLabel,
  noProviderHelpText,
  noProviderOptionLabel,
  openRouterProviderFromKind,
  openRouterProviderFromRoutingValue,
  openRouterProviderOptionsFor,
  openRouterProviderOptionsForCreate,
  openRouterRoutingOptions,
  openRouterRoutingValue,
  openRouterSortForPayload,
  openRouterSortFromRoutingValue,
  optionFor,
  optionSupportsRouteType,
  optionalPricingValueValid,
  overrideNotApplied,
  parseWeightDraft,
  pricingValueValid,
  primaryProviderOptions,
  resolvedOpenRouterProvider,
  routeErrorMessage,
  routeKey,
  routeLimitLabel,
  routeQuotaCurrentLimit,
  routeQuotaResetLabel,
  routeQuotaUsedPercent,
  routeTypeAllowedForStrategy,
  routeTypeLabel,
  routeTypeOptionsForStrategy,
  routeWeightKey,
  runtimePricingPayload,
  shownRouteValue,
  sourceLabel,
  usesNimbusAdmission,
  withCustomOpenRouterOption,
  withDefaultEffortMap,
  withModelLevels,
} from './providerRouteHelpers';

function makeRoute(overrides: Partial<ProviderRoute> = {}): ProviderRoute {
  return {
    model_id: 'model-a',
    strategy: 'fixed',
    route_id: 'model-a:featherless-api',
    route_type: 'on_demand',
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
    provider_model_id: 'vendor/model-a',
    quota_limit: null,
    concurrency_limit: null,
    endpoint_id: 'model-a:featherless-api',
    yaml_weight: 1,
    effective_weight: 1,
    source: 'yaml',
    updated_at: null,
    updated_by: null,
    batch_allowed: false,
    batch_allowed_default: false,
    batch_allowed_choice: null,
    ...overrides,
  } as ProviderRoute;
}

const providerOptions: ProviderRouteOption[] = [
  {
    provider: 'featherless',
    label: 'Featherless',
    kind: 'featherless',
    key_provider: 'featherless',
    default_base_url: 'https://api.featherless.ai/v1',
    route_types: ['concurrency'],
  },
  {
    provider: 'deepinfra',
    label: 'DeepInfra via OpenRouter',
    kind: 'openrouter[deepinfra]',
    key_provider: 'openrouter',
    default_base_url: 'https://openrouter.ai/api/v1',
    route_types: ['on_demand', 'concurrency'],
  },
  {
    provider: 'openrouter',
    label: 'OpenRouter',
    kind: 'openrouter',
    key_provider: 'openrouter',
    default_base_url: 'https://openrouter.ai/api/v1',
    route_types: ['on_demand', 'concurrency'],
  },
  {
    provider: 'chutes',
    label: 'Chutes',
    kind: 'chutes',
    key_provider: 'chutes',
    default_base_url: 'https://llm.chutes.ai/v1',
    route_types: ['quota'],
  },
  {
    provider: 'local_vllm',
    label: 'Local vLLM',
    kind: 'openai_compat',
    key_provider: 'local_vllm',
    default_base_url: 'http://127.0.0.1:8000/v1',
  },
];

describe('providerRouteHelpers', () => {
  describe('weight parsing and formatting', () => {
    it('formats integers without decimals and fractions to 3 decimal places', () => {
      expect(formatWeight(0)).toBe('0');
      expect(formatWeight(2)).toBe('2');
      expect(formatWeight(0.5)).toBe('0.500');
      expect(formatWeight(1.23456)).toBe('1.235');
    });

    it('parses valid non-negative weight drafts and rejects empty, negative, or non-finite values', () => {
      expect(parseWeightDraft('0')).toBe(0);
      expect(parseWeightDraft('2.5')).toBe(2.5);
      expect(parseWeightDraft('  1.25  ')).toBe(1.25);
      expect(parseWeightDraft('')).toBeNull();
      expect(parseWeightDraft('   ')).toBeNull();
      expect(parseWeightDraft('-0.1')).toBeNull();
      expect(parseWeightDraft('NaN')).toBeNull();
      expect(parseWeightDraft('Infinity')).toBeNull();
      expect(parseWeightDraft('abc')).toBeNull();
    });
  });

  describe('pricing validation and payload building', () => {
    it('validates required and optional pricing strings', () => {
      expect(pricingValueValid('0')).toBe(true);
      expect(pricingValueValid('0.14')).toBe(true);
      expect(pricingValueValid(' 1.5 ')).toBe(true);
      expect(pricingValueValid('')).toBe(false);
      expect(pricingValueValid('   ')).toBe(false);
      expect(pricingValueValid('-0.01')).toBe(false);
      expect(pricingValueValid('abc')).toBe(false);

      expect(optionalPricingValueValid('')).toBe(true);
      expect(optionalPricingValueValid('   ')).toBe(true);
      expect(optionalPricingValueValid('0.05')).toBe(true);
      expect(optionalPricingValueValid('-1')).toBe(false);
    });

    it('builds runtime pricing payloads trimming fields and omitting empty cache prices', () => {
      expect(
        runtimePricingPayload({
          ...EMPTY_CREATE_ROUTE_FORM,
          pricingPrompt: ' 0.14 ',
          pricingCompletion: ' 0.28 ',
          pricingCacheReads: ' ',
          pricingCacheWrites: '',
        }),
      ).toEqual({
        prompt: '0.14',
        completion: '0.28',
      });

      expect(
        runtimePricingPayload({
          ...EMPTY_CREATE_ROUTE_FORM,
          pricingPrompt: '0.14',
          pricingCompletion: '0.28',
          pricingCacheReads: ' 0.03 ',
          pricingCacheWrites: ' 0.17 ',
        }),
      ).toEqual({
        prompt: '0.14',
        completion: '0.28',
        input_cache_reads: '0.03',
        input_cache_writes: '0.17',
      });
    });
  });

  describe('error and confirmation predicates', () => {
    it('prefers gateway APIError messages and detects ADMIN_CONFIRMATION_REQUIRED', () => {
      const confirmationErr = new APIError('ADMIN_CONFIRMATION_REQUIRED', 'Confirm host', 403);
      const tokenErr = new APIError('UNAUTHORIZED', 'Upstream rejected invalid token', 400);
      const emptyApiErr = new APIError('UNKNOWN_ERROR', '', 500);

      expect(routeErrorMessage(confirmationErr)).toBe('Confirm host');
      expect(routeErrorMessage(tokenErr)).toBe('Upstream rejected invalid token');
      expect(routeErrorMessage(new Error('network failed'))).toBe('network failed');
      expect(routeErrorMessage(emptyApiErr)).toBeTruthy();

      expect(asksForConfirmation(confirmationErr)).toBe(true);
      expect(asksForConfirmation(tokenErr)).toBe(false);
      expect(asksForConfirmation(new Error('ADMIN_CONFIRMATION_REQUIRED'))).toBe(false);
    });
  });

  describe('route keys, levels, and labels', () => {
    it('builds distinct route and weight keys and propagates model reasoning levels', () => {
      const a1 = makeRoute({ model_id: 'model-a', route_id: 'r1', endpoint_id: 'e1' });
      const a2 = makeRoute({ model_id: 'model-a', route_id: 'r2', endpoint_id: 'e2' });
      const b1 = makeRoute({ model_id: 'model-b', route_id: 'r1', endpoint_id: 'e1' });

      expect(routeKey(a1)).not.toBe(routeKey(a2));
      expect(routeKey(a1)).not.toBe(routeKey(b1));
      expect(routeWeightKey(a1)).toBe('model-a\u0000e1');

      const coverage = { default_effort: 'high', levels: [{ effort: 'high', local: 0, cloud: 2 }] };
      const fresh = makeRoute({
        model_id: 'model-a',
        route_id: 'r1',
        model_reasoning_efforts_published: ['low', 'high'],
        model_reasoning_coverage: coverage,
      });
      const merged = withModelLevels([a1, a2, b1], fresh);
      expect(merged[0].model_reasoning_efforts_published).toEqual(['low', 'high']);
      expect(merged[1].model_reasoning_efforts_published).toEqual(['low', 'high']);
      expect(merged[1].model_reasoning_coverage).toEqual(coverage);
      expect(merged[2].model_reasoning_efforts_published).toBeUndefined();
    });

    it('formats route types, keys, sources, limits, batch titles, and status titles', () => {
      expect(routeTypeLabel('on_demand')).toBe('On-demand');
      expect(routeTypeLabel('quota')).toBe('Quota');
      expect(routeTypeLabel('concurrency')).toBe('Concurrency');
      expect(routeTypeLabel('custom_type')).toBe('custom_type');

      expect(
        keyLabel(
          makeRoute({
            api_key: { id: null, provider: 'lab', label: null, key_prefix: null, source: 'none' },
          }),
        ),
      ).toBe('No key');
      expect(keyLabel(makeRoute())).toBe('Configured default featherless key');
      expect(
        keyLabel(
          makeRoute({
            api_key: {
              id: 'k1',
              provider: 'openrouter',
              label: 'staging',
              key_prefix: 'sk-or...1234',
              source: 'db',
            },
          }),
        ),
      ).toBe('staging · sk-or...1234');
      expect(
        keyLabel(
          makeRoute({
            api_key: {
              id: 'k2',
              provider: 'openrouter',
              label: null,
              key_prefix: null,
              source: 'env',
            },
          }),
        ),
      ).toBe('env');

      expect(defaultKeyOptionLabel('', false)).toBe('No provider selected');
      expect(defaultKeyOptionLabel('lab', true)).toBe('No key');
      expect(defaultKeyOptionLabel('openrouter', false)).toBe('Configured default openrouter key');

      expect(noProviderOptionLabel('quota')).toBe('No quota providers available');
      expect(noProviderOptionLabel('concurrency')).toBe('No concurrency providers available');
      expect(noProviderOptionLabel('on_demand')).toBe('No providers available');
      expect(noProviderHelpText('quota')).toContain('quota provider');
      expect(noProviderHelpText('concurrency')).toContain('concurrency provider');
      expect(noProviderHelpText('on_demand')).toContain('route type');

      expect(overrideNotApplied(makeRoute({ source: 'override', override_applied: false }))).toBe(
        true,
      );
      expect(overrideNotApplied(makeRoute({ source: 'override', override_applied: true }))).toBe(
        false,
      );
      expect(sourceLabel(makeRoute({ source: 'override', override_applied: false }))).toBe(
        'Override not applied',
      );
      expect(sourceLabel(makeRoute({ source: 'override', override_applied: true }))).toBe(
        'Override active',
      );
      expect(sourceLabel(makeRoute({ source: 'runtime' }))).toBe('Runtime added');
      expect(sourceLabel(makeRoute({ source: 'yaml' }))).toBe('Config default');

      expect(routeLimitLabel(makeRoute({ route_type: 'on_demand' }))).toBe('Unlimited');
      expect(routeLimitLabel(makeRoute({ route_type: 'quota', quota_limit: 5000 }))).toBe(
        (5000).toLocaleString(),
      );
      expect(routeLimitLabel(makeRoute({ route_type: 'concurrency', concurrency_limit: 12 }))).toBe(
        '12',
      );
      expect(routeLimitLabel(makeRoute({ route_type: 'quota', quota_limit: null }))).toBe('—');

      expect(usesNimbusAdmission(makeRoute({ admission: 'nimbus' }))).toBe(true);
      expect(usesNimbusAdmission(makeRoute())).toBe(false);

      expect(inactiveRouteTitle(makeRoute({ strategy: 'nimbus' }), false)).toContain('excluded');
      expect(inactiveRouteTitle(makeRoute({ disabled: true }), true)).toContain('Disabled:');
      expect(inactiveRouteTitle(makeRoute({ disabled: false }), true)).toContain('weight is 0');

      expect(
        canEditConcurrencyLimit(
          makeRoute({
            source: 'runtime',
            route_type: 'concurrency',
            upstream_provider: 'openrouter',
            openrouter_provider: 'parasail',
          }),
        ),
      ).toBe(true);
      expect(
        canEditConcurrencyLimit(
          makeRoute({
            source: 'runtime',
            route_type: 'concurrency',
            upstream_provider: 'openrouter',
            openrouter_provider: null,
          }),
        ),
      ).toBe(false);
      expect(
        canEditConcurrencyLimit(
          makeRoute({
            admission: 'nimbus',
            source: 'runtime',
            route_type: 'concurrency',
            upstream_provider: 'openrouter',
            openrouter_provider: 'parasail',
          }),
        ),
      ).toBe(false);

      expect(
        batchTitle(
          makeRoute({
            batch_allowed: true,
            batch_allowed_default: true,
            batch_allowed_choice: null,
          }),
        ),
      ).toContain('Batch work may use it');
      expect(
        batchTitle(
          makeRoute({
            batch_allowed: true,
            batch_allowed_default: false,
            batch_allowed_choice: true,
          }),
        ),
      ).toContain('administrator allowed');
      expect(
        batchTitle(
          makeRoute({
            batch_allowed: false,
            batch_allowed_default: true,
            batch_allowed_choice: false,
          }),
        ),
      ).toContain('administrator forbade');

      expect(shownRouteValue(null)).toBe('(default)');
      expect(shownRouteValue(undefined)).toBe('(default)');
      expect(shownRouteValue('')).toBe('(default)');
      expect(shownRouteValue(42)).toBe('42');

      expect(isSwitchableRouteStrategy('fixed')).toBe(true);
      expect(isSwitchableRouteStrategy('routewise')).toBe(true);
      expect(isSwitchableRouteStrategy('nimbus')).toBe(true);
      expect(isSwitchableRouteStrategy('greedy')).toBe(false);
      expect(catalogRouterHeld('greedy')).toContain('greedy');
      expect(catalogRouterNote('greedy', 'model-a')).toContain('model-a');
    });
  });

  describe('quota formatting and percentage helpers', () => {
    it('computes current quota limit, clamped usage percentage, formatted values, and reset label', () => {
      expect(formatRouteQuotaValue(null)).toBe('—');
      expect(formatRouteQuotaValue(undefined)).toBe('—');
      expect(formatRouteQuotaValue(Number.NaN)).toBe('—');
      expect(formatRouteQuotaValue(4876.6)).toBe((4877).toLocaleString());

      const quotaRoute = makeRoute({
        route_type: 'quota',
        quota_limit: 5000,
        quota_current_limit: 4000,
        quota_remaining: 1000,
        quota_reset_at: '2026-07-04T16:00:00Z',
      });
      expect(routeQuotaCurrentLimit(quotaRoute)).toBe(4000);
      expect(routeQuotaUsedPercent(quotaRoute)).toBe(75);
      expect(routeQuotaResetLabel(quotaRoute)).toBeTruthy();

      expect(
        routeQuotaCurrentLimit(makeRoute({ quota_limit: 5000, quota_current_limit: null })),
      ).toBe(5000);
      expect(routeQuotaUsedPercent(makeRoute({ quota_limit: 5000, quota_remaining: -10 }))).toBe(
        100,
      );
      expect(routeQuotaUsedPercent(makeRoute({ quota_limit: 5000, quota_remaining: 6000 }))).toBe(
        0,
      );
      expect(routeQuotaUsedPercent(makeRoute({ quota_limit: 0, quota_remaining: 0 }))).toBeNull();
      expect(routeQuotaUsedPercent(makeRoute({ quota_limit: 5000 }))).toBeNull();
      expect(routeQuotaResetLabel(makeRoute({ quota_reset_at: 'not-a-date' }))).toBeNull();
      expect(routeQuotaResetLabel(makeRoute({ quota_reset_at: null }))).toBeNull();
    });
  });

  describe('OpenRouter and provider option helpers', () => {
    it('collapses OpenRouter provider options and extracts explicit plus kind-based pins', () => {
      expect(openRouterProviderFromKind('openrouter[deepinfra]')).toBe('deepinfra');
      expect(openRouterProviderFromKind('openrouter[vendor/sub]')).toBe('vendor/sub');
      expect(openRouterProviderFromKind('openrouter')).toBeNull();
      expect(isOpenRouterOption(providerOptions[1])).toBe(true);
      expect(isOpenRouterOption(providerOptions[2])).toBe(true);
      expect(isOpenRouterOption(providerOptions[0])).toBe(false);

      const primary = primaryProviderOptions(providerOptions);
      expect(primary.map((o) => o.provider)).toEqual([
        'featherless',
        'chutes',
        'local_vllm',
        'openrouter',
      ]);
      expect(optionFor(primary, 'chutes')?.label).toBe('Chutes');
      expect(optionSupportsRouteType(providerOptions[0], 'concurrency')).toBe(true);
      expect(optionSupportsRouteType(providerOptions[0], 'on_demand')).toBe(false);
      expect(optionSupportsRouteType(providerOptions[4], 'quota')).toBe(true);

      const merged = openRouterProviderOptionsFor(providerOptions, [
        { provider: 'parasail', label: 'Parasail' },
      ]);
      expect(merged).toEqual([
        OPENROUTER_AUTO_OPTION,
        { provider: 'parasail', label: 'Parasail' },
        { provider: 'deepinfra', label: 'DeepInfra' },
      ]);
    });

    it('maps OpenRouter routing values, groups options, validates custom slugs, and resolves sort payloads', () => {
      const base: OpenRouterProviderOption[] = [
        OPENROUTER_AUTO_OPTION,
        { provider: 'deepinfra', label: 'DeepInfra' },
      ];
      expect(ensureOpenRouterProviderOption(base, 'parasail')).toEqual([
        ...base,
        { provider: 'parasail', label: 'parasail' },
      ]);
      expect(ensureOpenRouterProviderOption(base, 'deepinfra')).toBe(base);
      expect(ensureOpenRouterProviderOption(base, OPENROUTER_PROVIDER_CUSTOM)).toBe(base);

      const withCustom = withCustomOpenRouterOption(base);
      expect(withCustom).toEqual([...base, OPENROUTER_CUSTOM_OPTION]);
      expect(withCustomOpenRouterOption(withCustom)).toBe(withCustom);

      expect(openRouterRoutingValue('deepinfra', 'price')).toBe('provider:deepinfra');
      expect(openRouterRoutingValue('', 'latency')).toBe('sort:latency');
      expect(openRouterRoutingValue('', '')).toBe('auto');

      expect(openRouterProviderFromRoutingValue('provider:deepinfra')).toBe('deepinfra');
      expect(openRouterProviderFromRoutingValue('sort:price')).toBe('');
      expect(openRouterSortFromRoutingValue('sort:throughput')).toBe('throughput');
      expect(openRouterSortFromRoutingValue('provider:deepinfra')).toBe('');

      const autoAndPinned = openRouterRoutingOptions(withCustom, true);
      expect(autoAndPinned[0]).toEqual({ value: 'auto', label: 'Auto' });
      expect(autoAndPinned.some((o) => o.value === 'sort:price')).toBe(true);
      expect(autoAndPinned.some((o) => o.value === 'provider:deepinfra')).toBe(true);
      expect(autoAndPinned.some((o) => o.value === `provider:${OPENROUTER_PROVIDER_CUSTOM}`)).toBe(
        true,
      );

      const pinnedOnly = openRouterRoutingOptions(withCustom, false);
      expect(pinnedOnly.every((o) => o.value.startsWith('provider:'))).toBe(true);

      const grouped = groupOpenRouterRouting(autoAndPinned);
      expect(grouped.map((g) => g.label)).toEqual(['Let OpenRouter choose', 'Pin a provider']);
      expect(groupOpenRouterRouting(pinnedOnly).map((g) => g.label)).toEqual(['Pin a provider']);

      expect(resolvedOpenRouterProvider(OPENROUTER_PROVIDER_CUSTOM, '  parasail/fp8  ')).toBe(
        'parasail/fp8',
      );
      expect(resolvedOpenRouterProvider(OPENROUTER_PROVIDER_CUSTOM, '   ')).toBeNull();
      expect(resolvedOpenRouterProvider('deepinfra', '')).toBe('deepinfra');
      expect(resolvedOpenRouterProvider('', '')).toBeNull();

      expect(customOpenRouterProviderValid('deepinfra', 'invalid space')).toBe(true);
      expect(customOpenRouterProviderValid(OPENROUTER_PROVIDER_CUSTOM, 'parasail/fp8')).toBe(true);
      expect(customOpenRouterProviderValid(OPENROUTER_PROVIDER_CUSTOM, 'bad slug')).toBe(false);
      expect(customOpenRouterProviderValid(OPENROUTER_PROVIDER_CUSTOM, '')).toBe(false);

      expect(openRouterSortForPayload('openrouter', '', 'price')).toBe('price');
      expect(openRouterSortForPayload('openrouter', '', '')).toBeNull();
      expect(openRouterSortForPayload('openrouter', 'deepinfra', 'price')).toBeNull();
      expect(openRouterSortForPayload('featherless', '', 'price')).toBeNull();
    });

    it('filters providers and OpenRouter pins for create flows and finds default provider model IDs', () => {
      expect(routeTypeAllowedForStrategy('on_demand', false)).toBe(true);
      expect(routeTypeAllowedForStrategy('quota', false)).toBe(false);
      expect(routeTypeAllowedForStrategy('quota', true)).toBe(true);
      expect(routeTypeOptionsForStrategy(false).map((o) => o.value)).toEqual(['on_demand']);
      expect(routeTypeOptionsForStrategy(true).map((o) => o.value)).toEqual([
        'on_demand',
        'quota',
        'concurrency',
      ]);

      const primary = primaryProviderOptions(providerOptions);
      const existingRoutes = [
        makeRoute({
          route_type: 'concurrency',
          provider: 'featherless',
          upstream_provider: 'featherless',
          provider_model_id: 'featherless/model-a',
        }),
        makeRoute({
          route_type: 'concurrency',
          provider: 'openrouter',
          upstream_provider: 'openrouter',
          key_provider: 'openrouter',
          openrouter_provider: 'deepinfra',
          provider_model_id: 'openrouter/model-a',
        }),
      ];

      expect(
        createProviderOptionsFor(primary, 'concurrency', existingRoutes).map((o) => o.provider),
      ).toEqual(['local_vllm', 'openrouter']);
      expect(defaultProviderModelIdFor('openrouter', existingRoutes)).toBe('openrouter/model-a');
      expect(defaultProviderModelIdFor('chutes', existingRoutes)).toBe('');

      const allOrOptions: OpenRouterProviderOption[] = [
        OPENROUTER_AUTO_OPTION,
        { provider: 'deepinfra', label: 'DeepInfra' },
        { provider: 'parasail', label: 'Parasail' },
      ];
      expect(
        openRouterProviderOptionsForCreate(allOrOptions, 'concurrency', existingRoutes).map(
          (o) => o.provider,
        ),
      ).toEqual(['parasail']);
      expect(
        openRouterProviderOptionsForCreate(allOrOptions, 'on_demand', existingRoutes).map(
          (o) => o.provider,
        ),
      ).toEqual(['', 'deepinfra', 'parasail']);
    });
  });

  describe('endpoint canonicalization, effort map helpers, and form signatures', () => {
    it('canonicalizes endpoint URLs consistently across case, default protocol, and trailing slashes', () => {
      expect(canonicalEndpointUrl('https://API.Featherless.ai/v1/')).toBe(
        'https://api.featherless.ai/v1',
      );
      expect(canonicalEndpointUrl('  api.featherless.ai/v1/// ')).toBe(
        'https://api.featherless.ai/v1',
      );
      expect(canonicalEndpointUrl('http://localhost:8000/v1/')).toBe('http://localhost:8000/v1');
    });

    it('fills default effort maps and decides when to omit or clear reasoning_effort_map', () => {
      const defaults: RouteCapabilities = {
        context_length: 128000,
        max_output_length: 8192,
        input_modalities: ['text'],
        supports_tools: true,
        reasoning_effort_map: { low: 'low', high: 'xhigh' },
      };
      const baseDraft: RuntimeModelCapabilities = {
        context_length: 128000,
        max_output_length: 4096,
        input_modalities: ['text'],
        supports_tools: true,
      };

      expect(withDefaultEffortMap(null, defaults)).toBeNull();
      expect(withDefaultEffortMap(baseDraft, defaults)?.reasoning_effort_map).toEqual({
        low: 'low',
        high: 'xhigh',
      });

      const customDraft: RuntimeModelCapabilities = {
        ...baseDraft,
        reasoning_effort_map: { high: 'max' },
      };
      expect(withDefaultEffortMap(customDraft, defaults)).toBe(customDraft);
      expect(effortMapToSend(customDraft, defaults, defaults)).toBe(customDraft);

      const defaultMatchingDraft: RuntimeModelCapabilities = {
        ...baseDraft,
        reasoning_effort_map: { low: 'low', high: 'xhigh' },
      };
      expect(effortMapToSend(defaultMatchingDraft, defaults, defaults)).toEqual(baseDraft);
      expect(
        effortMapToSend(defaultMatchingDraft, defaults, {
          ...defaults,
          reasoning_effort_map: { high: 'max' },
        }),
      ).toEqual({ ...baseDraft, reasoning_effort_map: null });
    });

    it('serializes form signatures deterministically', () => {
      expect(formSignature({ a: 1, b: 'x' })).toBe(formSignature({ a: 1, b: 'x' }));
      expect(formSignature({ a: 1, b: 'x' })).not.toBe(formSignature({ a: 1, b: 'y' }));
    });
  });
});
