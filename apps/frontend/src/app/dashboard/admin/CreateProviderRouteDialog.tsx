'use client';

import {
  FormEvent,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
  type RefObject,
} from 'react';

import { Select } from '@/components/ui/Select';
import {
  OpenRouterProviderOption,
  ProviderApiKeyItem,
  ProviderRoute,
  ProviderRouteOption,
  ProviderRouteStrategy,
  ProviderRouteType,
  Role,
  type RouteEffortPreview,
  createProviderRouteCandidate,
  createProviderRouteModel,
  listOpenRouterProviderOptions,
  listProviderKeys,
  previewRouteEffortPreset,
  verifyProviderRouteCandidate,
  verifyProviderRouteModel,
} from '@/lib/api/admin';
import { useAccountToast } from '@/lib/hooks/useAccountToast';
import { useDialogFocusTrap } from '@/lib/hooks/useDialogFocusTrap';
import { useMoney } from '@/lib/hooks/useMoney';

import {
  RouteCapabilityFields,
  capabilityDraftFrom,
  emptyCapabilityDraft,
  readCapabilityDraft,
} from './RouteCapabilityFields';
import { RouteDeploymentField, inferDeploymentType } from './RouteDeploymentField';
import { OPENROUTER_PROVIDER_AUTO } from './routeTargetLabel';
import {
  EMPTY_CREATE_ROUTE_FORM,
  EMPTY_OPENROUTER_PROVIDER_OPTIONS,
  EMPTY_PROVIDER_ROUTES,
  MODEL_ROLE_OPTIONS,
  OPENROUTER_PROVIDER_CUSTOM,
  ROUTE_TYPE_LABELS,
  STRATEGY_LABELS,
  createProviderOptionsFor,
  customOpenRouterProviderValid,
  defaultKeyOptionLabel,
  defaultProviderModelIdFor,
  formSignature,
  groupOpenRouterRouting,
  noProviderHelpText,
  noProviderOptionLabel,
  openRouterProviderFromRoutingValue,
  openRouterProviderOptionsFor,
  openRouterProviderOptionsForCreate,
  openRouterRoutingOptions,
  openRouterRoutingValue,
  openRouterSortForPayload,
  openRouterSortFromRoutingValue,
  optionFor,
  optionalPricingValueValid,
  pricingValueValid,
  resolvedOpenRouterProvider,
  routeErrorMessage,
  routeTypeAllowedForStrategy,
  routeTypeOptionsForStrategy,
  runtimePricingPayload,
  withCustomOpenRouterOption,
  type CreateRouteForm,
} from './providerRouteHelpers';

/**
 * What a route save's confirmation says when the save changes more than where
 * the provider's keys go. Without one, it asks about the keys' new address.
 */
export interface RouteSavePrompt {
  title: string;
  /** What the save does, in a sentence or two the password request follows. */
  body: ReactNode;
  confirmLabel: string;
  /** Why Confirm did nothing: no password was entered. */
  missingPassword: string;
}

export type PerformRouteSave = (
  save: (password?: string) => Promise<void>,
  baseUrl: string,
  prompt?: RouteSavePrompt,
) => Promise<string | null>;

export type CreateRouteDialogMode = 'route' | 'model';

interface CreateProviderRouteDialogProps {
  mode: CreateRouteDialogMode;
  selectedModel: string;
  models: string[];
  modelRoutes: ProviderRoute[];
  selectedRoutes: ProviderRoute[];
  strategy: string;
  isNimbus: boolean;
  usesRoutewise: boolean;
  catalogRouter: string | null;
  providerOptions: ProviderRouteOption[];
  providerSelectBaseOptions: ProviderRouteOption[];
  openRouterProviderOptions: OpenRouterProviderOption[];
  confirmationBusy: boolean;
  confirmationOpen?: boolean;
  restoreFocusRef?: RefObject<HTMLElement | null>;
  performRouteSave: PerformRouteSave;
  onClose: () => void;
  onCreated: (created: ProviderRoute, isNewModel: boolean) => void;
}

function initialCreateForm({
  creatingModel,
  isNimbus,
  modelRoutes,
  selectedRoutes,
  providerOptions,
  providerSelectBaseOptions,
  openRouterProviderOptions,
}: {
  creatingModel: boolean;
  isNimbus: boolean;
  modelRoutes: ProviderRoute[];
  selectedRoutes: ProviderRoute[];
  providerOptions: ProviderRouteOption[];
  providerSelectBaseOptions: ProviderRouteOption[];
  openRouterProviderOptions: OpenRouterProviderOption[];
}): CreateRouteForm {
  const baseOpenRouterOptions = openRouterProviderOptionsFor(
    providerOptions,
    openRouterProviderOptions,
  );
  const existingRoutes = creatingModel ? EMPTY_PROVIDER_ROUTES : modelRoutes;
  const firstProvider = createProviderOptionsFor(
    providerSelectBaseOptions,
    EMPTY_CREATE_ROUTE_FORM.routeType,
    existingRoutes,
  )[0];
  const availableOpenRouterProviders = openRouterProviderOptionsForCreate(
    baseOpenRouterOptions,
    EMPTY_CREATE_ROUTE_FORM.routeType,
    existingRoutes,
  );
  const nextOpenRouterProvider =
    firstProvider?.provider === 'openrouter'
      ? (availableOpenRouterProviders[0]?.provider ?? OPENROUTER_PROVIDER_CUSTOM)
      : OPENROUTER_PROVIDER_AUTO;

  if (creatingModel) {
    return {
      ...EMPTY_CREATE_ROUTE_FORM,
      deploymentType: inferDeploymentType(firstProvider?.default_base_url),
      upstreamProvider: firstProvider?.provider ?? '',
      openRouterProvider: nextOpenRouterProvider,
      customOpenRouterProvider: '',
      openRouterSort: '',
      baseUrl: firstProvider?.default_base_url ?? '',
      providerModelId: '',
    };
  }

  return {
    ...EMPTY_CREATE_ROUTE_FORM,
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
  };
}

export function CreateProviderRouteDialog({
  mode,
  selectedModel,
  models,
  modelRoutes,
  selectedRoutes,
  strategy,
  isNimbus,
  usesRoutewise,
  catalogRouter,
  providerOptions,
  providerSelectBaseOptions,
  openRouterProviderOptions,
  confirmationBusy,
  confirmationOpen = false,
  restoreFocusRef,
  performRouteSave,
  onClose,
  onCreated,
}: CreateProviderRouteDialogProps) {
  const creatingModel = mode === 'model';
  const money = useMoney();
  const toast = useAccountToast();
  const overlayRef = useRef<HTMLDivElement>(null);
  const dialogRef = useRef<HTMLDivElement>(null);

  useDialogFocusTrap({
    containerRef: dialogRef,
    inertContainerRef: overlayRef,
    escapeDisabled: confirmationBusy || confirmationOpen,
    focusKey: mode,
    getInitialFocus: () =>
      dialogRef.current?.querySelector<HTMLElement>(
        creatingModel ? '#new-model-id' : '#new-route-provider',
      ),
    getRestoreFocus: () => restoreFocusRef?.current,
    onEscape: onClose,
  });

  const [createForm, setCreateForm] = useState<CreateRouteForm>(() =>
    initialCreateForm({
      creatingModel,
      isNimbus,
      modelRoutes,
      selectedRoutes,
      providerOptions,
      providerSelectBaseOptions,
      openRouterProviderOptions,
    }),
  );
  const [createDeploymentTouched, setCreateDeploymentTouched] = useState(false);
  const [newModelId, setNewModelId] = useState('');
  const [newModelStrategy, setNewModelStrategy] = useState<ProviderRouteStrategy>('fixed');
  const [newModelRequiredRole, setNewModelRequiredRole] = useState<Role>('admin');
  const [createKeyOptions, setCreateKeyOptions] = useState<ProviderApiKeyItem[]>([]);
  const [createKeysLoading, setCreateKeysLoading] = useState(false);
  const [discoveredOpenRouterProviders, setDiscoveredOpenRouterProviders] = useState<{
    modelId: string;
    providers: OpenRouterProviderOption[];
  } | null>(null);
  const [openRouterProvidersLoading, setOpenRouterProvidersLoading] = useState(false);
  const [effortPreview, setEffortPreview] = useState<{
    key: string;
    preview: RouteEffortPreview | null;
  }>();
  const [createError, setCreateError] = useState<string | null>(null);
  const [verifyingCreateRoute, setVerifyingCreateRoute] = useState(false);
  const [verifiedCreateSignature, setVerifiedCreateSignature] = useState<string | null>(null);
  const mountedRef = useRef(true);
  const verifySeqRef = useRef(0);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const createTargetRoutes = creatingModel ? EMPTY_PROVIDER_ROUTES : modelRoutes;
  const newModelIdValue = newModelId.trim();
  const newModelIdAvailable = !newModelIdValue || !models.includes(newModelIdValue);

  const activeOpenRouterProviderModelId =
    createForm.upstreamProvider === 'openrouter' ? createForm.providerModelId.trim() : '';
  const discoveredOpenRouterProviderOptions =
    discoveredOpenRouterProviders?.modelId === activeOpenRouterProviderModelId
      ? discoveredOpenRouterProviders.providers
      : EMPTY_OPENROUTER_PROVIDER_OPTIONS;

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

  const selectedCreateOpenRouterProvider = resolvedOpenRouterProvider(
    createForm.openRouterProvider,
    createForm.customOpenRouterProvider,
  );

  const effortProvider = createForm.upstreamProvider;
  const effortModel = createForm.providerModelId.trim();
  const effortUrl = createForm.baseUrl.trim();
  const effortPin = effortProvider === 'openrouter' ? selectedCreateOpenRouterProvider : null;
  const effortPreviewKey = JSON.stringify([
    effortProvider,
    effortModel,
    effortUrl,
    effortPin,
    null,
  ]);
  const selectedEffort = effortPreview?.key === effortPreviewKey ? effortPreview.preview : null;
  const selectedEffortPreset = selectedEffort && 'label' in selectedEffort ? selectedEffort : null;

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

  const createVerificationSignature = formSignature({
    model_id: creatingModel ? newModelIdValue : selectedModel,
    strategy: creatingModel ? newModelStrategy : strategy,
    required_role: creatingModel ? newModelRequiredRole : undefined,
    prices: creatingModel ? runtimePricing : undefined,
    currency: money.currency,
    capabilities: runtimeCapabilities,
    payload: createRoutePayload,
  });
  const createRouteVerified = verifiedCreateSignature === createVerificationSignature;

  const createKeyProvider = useMemo(() => {
    const provider = optionFor(providerSelectBaseOptions, createForm.upstreamProvider);
    return provider?.key_provider ?? createForm.upstreamProvider;
  }, [createForm.upstreamProvider, providerSelectBaseOptions]);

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

  const createProviderOptions = useMemo(
    () =>
      createProviderOptionsFor(providerSelectBaseOptions, createForm.routeType, createTargetRoutes),
    [createForm.routeType, providerSelectBaseOptions, createTargetRoutes],
  );

  useEffect(() => {
    if (createRouteTypeValid) return;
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
    createRouteTypeValid,
    createTargetRoutes,
    openRouterSelectOptions,
    providerSelectBaseOptions,
  ]);

  useEffect(() => {
    if (!createKeyProvider) return undefined;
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
  }, [createKeyProvider, toast]);

  useEffect(() => {
    if (!effortProvider || !effortModel || !effortUrl) return undefined;
    let cancelled = false;
    const timeout = window.setTimeout(() => {
      void previewRouteEffortPreset(effortProvider, effortModel, effortUrl, effortPin, null)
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
  }, [effortPreviewKey, effortProvider, effortModel, effortUrl, effortPin]);

  useEffect(() => {
    setOpenRouterProvidersLoading(false);
    if (!activeOpenRouterProviderModelId.includes('/')) return undefined;
    const targetModelId = activeOpenRouterProviderModelId;
    let cancelled = false;
    const timeout = window.setTimeout(() => {
      setOpenRouterProvidersLoading(true);
      void listOpenRouterProviderOptions(targetModelId)
        .then((resp) => {
          if (cancelled) return;
          setDiscoveredOpenRouterProviders({
            modelId: targetModelId,
            providers: resp.providers,
          });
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
      setOpenRouterProvidersLoading(false);
    };
  }, [activeOpenRouterProviderModelId]);

  useEffect(() => {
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
    createForm.upstreamProvider,
    createOpenRouterProviderOptions,
    createProviderOptions,
    createTargetRoutes,
    creatingModel,
    isNimbus,
  ]);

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
      onCreated(created, model);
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
    if (failure && mountedRef.current) setCreateError(failure);
  };

  const onCreateVerify = async () => {
    if (!createFormValid) return;
    // createFormValid already requires it; this check narrows the type.
    if (!runtimeCapabilities) return;
    const seq = ++verifySeqRef.current;
    const signature = createVerificationSignature;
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
      if (!mountedRef.current || seq !== verifySeqRef.current) return;
      setVerifiedCreateSignature(signature);
      toast.success(creatingModel ? 'Model route verified' : 'Provider route verified');
    } catch (err) {
      if (!mountedRef.current || seq !== verifySeqRef.current) return;
      setVerifiedCreateSignature(null);
      toast.error(`Verify failed: ${routeErrorMessage(err)}`);
    } finally {
      if (mountedRef.current && seq === verifySeqRef.current) setVerifyingCreateRoute(false);
    }
  };

  return (
    <div ref={overlayRef} className="fixed inset-0 !m-0 z-50 overflow-y-auto bg-black/50 px-4 py-8">
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby="create-provider-route-title"
        tabIndex={-1}
        className="mx-auto w-full max-w-5xl rounded-lg border border-gray-200 bg-white p-4 shadow-xl focus:outline-none"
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
              onClick={onClose}
              disabled={confirmationBusy}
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
                  disabled={confirmationBusy}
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
                  disabled={confirmationBusy}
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
                  disabled={confirmationBusy}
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
                  disabled={confirmationBusy}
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
                  disabled={confirmationBusy}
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
                  disabled={confirmationBusy}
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
                  disabled={confirmationBusy}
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
              disabled={confirmationBusy}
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
                  disabled={confirmationBusy}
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
              <label className="text-[12px] font-medium text-gray-500" htmlFor="new-route-provider">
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
                disabled={confirmationBusy}
              />
              {createProviderOptions.length === 0 && (
                <p className="mt-1 text-[11px] leading-5 text-gray-500">
                  {noProviderHelpText(createForm.routeType)}
                </p>
              )}
            </div>
            <div>
              <label className="text-[12px] font-medium text-gray-500" htmlFor="new-route-api-key">
                API key
              </label>
              <Select
                id="new-route-api-key"
                value={createForm.apiKeyId}
                onValueChange={(apiKeyId) => setCreateForm((current) => ({ ...current, apiKeyId }))}
                disabled={createKeysLoading || confirmationBusy}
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
                disabled={confirmationBusy}
              />
            </div>
            <div>
              <label className="text-[12px] font-medium text-gray-500" htmlFor="new-route-model-id">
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
                disabled={confirmationBusy}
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
              disabled={confirmationBusy}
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
                  disabled={confirmationBusy}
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
                    disabled={confirmationBusy}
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
                    disabled={confirmationBusy}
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
                    disabled={confirmationBusy}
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
                    disabled={confirmationBusy}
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
              onClick={onClose}
              disabled={confirmationBusy}
              className="rounded-md border border-gray-200 bg-white px-4 py-2 text-[13px] font-medium text-gray-700 transition hover:bg-gray-50 disabled:cursor-not-allowed disabled:opacity-40"
            >
              Cancel
            </button>
            <button
              type="button"
              onClick={onCreateVerify}
              disabled={verifyingCreateRoute || confirmationBusy || !createFormValid}
              className={
                createRouteVerified
                  ? 'rounded-md border border-emerald-600 bg-emerald-600 px-4 py-2 text-[13px] font-medium text-white transition hover:bg-emerald-500 disabled:cursor-not-allowed disabled:opacity-40'
                  : 'rounded-md border border-gray-200 bg-white px-4 py-2 text-[13px] font-medium text-gray-700 transition hover:bg-gray-50 disabled:cursor-not-allowed disabled:opacity-40'
              }
            >
              {verifyingCreateRoute ? 'Verifying…' : createRouteVerified ? 'Verified' : 'Verify'}
            </button>
            <button
              type="submit"
              disabled={confirmationBusy || !createFormValid}
              className="rounded-md bg-gray-900 px-4 py-2 text-[13px] font-medium text-white transition hover:bg-gray-700 disabled:cursor-not-allowed disabled:opacity-40"
            >
              {confirmationBusy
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
  );
}
