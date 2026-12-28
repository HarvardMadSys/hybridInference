'use client';

import Link from 'next/link';
import { FormEvent, useEffect, useMemo, useRef, useState, type RefObject } from 'react';

import type { Change } from '@/components/features/admin/confirm/ChangeList';
import { EditBar } from '@/components/features/admin/confirm/EditBar';
import { ROUTING_MODELS_PATH } from '@/components/features/admin/routingRoutes';
import { Select } from '@/components/ui/Select';
import {
  OpenRouterProviderOption,
  ProviderApiKeyItem,
  ProviderRoute,
  ProviderRouteOption,
  ProviderRouteType,
  RouteDeploymentType,
  type RouteEffortPreview,
  listOpenRouterProviderOptions,
  listProviderKeys,
  previewRouteEffortPreset,
  resetProviderRouteCapabilities,
  updateProviderRoute,
  updateProviderRouteCandidate,
  updateProviderRouteCapabilities,
  verifyProviderRoute,
} from '@/lib/api/admin';
import { useAccountToast } from '@/lib/hooks/useAccountToast';
import { useDialogFocusTrap } from '@/lib/hooks/useDialogFocusTrap';

import type { PerformRouteSave } from './CreateProviderRouteDialog';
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
} from './RouteCapabilityFields';
import { RouteDeploymentField, inferDeploymentType } from './RouteDeploymentField';
import {
  OPENROUTER_PROVIDER_AUTO,
  routeOpenRouterProvider,
  routePrimaryProvider,
  routePrimaryUpstreamProvider,
} from './routeTargetLabel';
import {
  CAPABILITY_FIELDS_INVALID,
  EMPTY_OPENROUTER_PROVIDER_OPTIONS,
  OPENROUTER_PROVIDER_CUSTOM,
  ROUTE_EDIT_FIELD_LABELS,
  canonicalEndpointUrl,
  customOpenRouterProviderValid,
  defaultKeyOptionLabel,
  defaultProviderModelIdFor,
  effortMapToSend,
  ensureOpenRouterProviderOption,
  formSignature,
  groupOpenRouterRouting,
  openRouterProviderFromRoutingValue,
  openRouterProviderOptionsFor,
  openRouterRoutingOptions,
  openRouterRoutingValue,
  openRouterSortForPayload,
  openRouterSortFromRoutingValue,
  optionFor,
  optionSupportsRouteType,
  resolvedOpenRouterProvider,
  routeErrorMessage,
  routeTypeLabel,
  shownRouteValue,
  withCustomOpenRouterOption,
  withDefaultEffortMap,
  type CapabilitySave,
  type RouteForm,
} from './providerRouteHelpers';

interface EditProviderRouteDialogProps {
  route: ProviderRoute;
  selectedRoutes: ProviderRoute[];
  providerOptions: ProviderRouteOption[];
  providerSelectBaseOptions: ProviderRouteOption[];
  openRouterProviderOptions: OpenRouterProviderOption[];
  confirmationBusy: boolean;
  confirmationOpen?: boolean;
  restoreFocusRef?: RefObject<HTMLElement | null>;
  performRouteSave: PerformRouteSave;
  onClose: () => void;
  onSaved: (updated: ProviderRoute, target: ProviderRoute) => void;
}

function initialEditForm(route: ProviderRoute): RouteForm {
  return {
    upstreamProvider: routePrimaryUpstreamProvider(route),
    openRouterProvider: routeOpenRouterProvider(route),
    customOpenRouterProvider: '',
    openRouterSort: route.openrouter_sort ?? '',
    baseUrl: route.base_url,
    deploymentType: null,
    apiKeyId: route.api_key_id ?? '',
    providerModelId: route.provider_model_id ?? '',
    quotaLimit: route.quota_limit ? String(route.quota_limit) : '',
    concurrencyLimit: route.concurrency_limit ? String(route.concurrency_limit) : '',
  };
}

function initialEditCapabilityDraft(route: ProviderRoute): CapabilityDraft {
  return route.capabilities
    ? capabilityDraftFrom({
        ...route.capabilities,
        reasoning_effort_map:
          route.reasoning_effort_source === 'preset'
            ? null
            : route.capabilities.reasoning_effort_map,
      })
    : emptyCapabilityDraft;
}

export function EditProviderRouteDialog({
  route,
  selectedRoutes,
  providerOptions,
  providerSelectBaseOptions,
  openRouterProviderOptions,
  confirmationBusy,
  confirmationOpen = false,
  restoreFocusRef,
  performRouteSave,
  onClose,
  onSaved,
}: EditProviderRouteDialogProps) {
  const toast = useAccountToast();
  const overlayRef = useRef<HTMLDivElement>(null);
  const dialogRef = useRef<HTMLDivElement>(null);

  useDialogFocusTrap({
    containerRef: dialogRef,
    inertContainerRef: overlayRef,
    escapeDisabled: confirmationBusy || confirmationOpen,
    focusKey: `${route.model_id}\u0000${route.route_id}`,
    getInitialFocus: () => dialogRef.current?.querySelector<HTMLElement>('#route-provider'),
    getRestoreFocus: () => restoreFocusRef?.current,
    onEscape: onClose,
  });

  const [form, setForm] = useState<RouteForm>(() => initialEditForm(route));
  // The edited route's capability fields as typed, saved with its other fields.
  const [editCapabilityDraft, setEditCapabilityDraft] = useState<CapabilityDraft>(() =>
    initialEditCapabilityDraft(route),
  );
  // Restore defaults was chosen: saving returns the route to its defaults even
  // where the values set in the console already equal them.
  const [capabilityRestoreChosen, setCapabilityRestoreChosen] = useState(false);
  const [effortRestoreChosen, setEffortRestoreChosen] = useState(false);
  const [effortPreview, setEffortPreview] = useState<{
    key: string;
    preview: RouteEffortPreview | null;
  }>();
  const [keyOptions, setKeyOptions] = useState<ProviderApiKeyItem[]>([]);
  const [keysLoading, setKeysLoading] = useState(false);
  const [discoveredOpenRouterProviders, setDiscoveredOpenRouterProviders] = useState<{
    modelId: string;
    providers: OpenRouterProviderOption[];
  } | null>(null);
  const [openRouterProvidersLoading, setOpenRouterProvidersLoading] = useState(false);
  const [routeEditError, setRouteEditError] = useState<string | null>(null);
  const [verifying, setVerifying] = useState(false);
  const [verifiedEditSignature, setVerifiedEditSignature] = useState<string | null>(null);
  const mountedRef = useRef(true);
  const verifySeqRef = useRef(0);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const activeOpenRouterProviderModelId =
    form.upstreamProvider === 'openrouter' ? form.providerModelId.trim() : '';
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

  const editEffortTargetChanged = Boolean(
    routePrimaryUpstreamProvider(route) !== form.upstreamProvider ||
    (form.upstreamProvider === 'openrouter' &&
      selectedOpenRouterProvider !==
        resolvedOpenRouterProvider(routeOpenRouterProvider(route), '')) ||
    canonicalEndpointUrl(route.base_url) !== canonicalEndpointUrl(form.baseUrl) ||
    (route.provider_model_id ?? '') !== form.providerModelId.trim(),
  );
  const effortProvider = editEffortTargetChanged ? form.upstreamProvider : '';
  const effortModel = editEffortTargetChanged ? form.providerModelId.trim() : '';
  const effortUrl = editEffortTargetChanged ? form.baseUrl.trim() : '';
  const effortPin = effortProvider === 'openrouter' ? selectedOpenRouterProvider : null;
  const effortRoutePath = editEffortTargetChanged ? `${route.model_id}/${route.route_id}` : null;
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

  const editingRuntimeRoute = route.source === 'runtime';
  // A live strategy switch does not release the catalog's engine and socket binding.
  const editingLeaseRoute = route.admission === 'nimbus';
  // A runtime quota route owns its local quota; a config route gets one only
  // while an override provider serves it.
  const editsLocalQuota =
    route.route_type === 'quota' &&
    (editingRuntimeRoute ||
      form.upstreamProvider !== routePrimaryProvider(route) ||
      (form.upstreamProvider === 'openrouter' &&
        (selectedOpenRouterProvider ?? OPENROUTER_PROVIDER_AUTO) !==
          routeOpenRouterProvider(route)));
  const parsedQuotaLimit = editsLocalQuota ? Number.parseInt(form.quotaLimit, 10) : null;
  const quotaLimitValid =
    !editsLocalQuota ||
    (parsedQuotaLimit !== null && Number.isInteger(parsedQuotaLimit) && parsedQuotaLimit > 0);
  const editsConcurrencyLimit = route.route_type === 'concurrency';
  const parsedConcurrencyLimit = editsConcurrencyLimit
    ? Number.parseInt(form.concurrencyLimit, 10)
    : null;
  const concurrencyLimitValid =
    !editsConcurrencyLimit ||
    (parsedConcurrencyLimit !== null &&
      Number.isInteger(parsedConcurrencyLimit) &&
      parsedConcurrencyLimit > 0);
  const formOpenRouterProviderValid = customOpenRouterProviderValid(
    form.openRouterProvider,
    form.customOpenRouterProvider,
  );
  const editFormValid =
    Boolean(form.upstreamProvider) &&
    Boolean(form.baseUrl.trim()) &&
    Boolean(form.providerModelId.trim()) &&
    formOpenRouterProviderValid &&
    quotaLimitValid &&
    concurrencyLimitValid;

  const editDeploymentType: RouteDeploymentType =
    form.deploymentType ??
    (form.upstreamProvider === routePrimaryUpstreamProvider(route) &&
    (form.upstreamProvider !== 'openrouter' ||
      selectedOpenRouterProvider ===
        resolvedOpenRouterProvider(routeOpenRouterProvider(route), '')) &&
    canonicalEndpointUrl(form.baseUrl) === canonicalEndpointUrl(route.base_url)
      ? (route.deployment_type ?? inferDeploymentType(route.base_url))
      : inferDeploymentType(form.baseUrl));

  const editRoutePayload = useMemo(
    () => ({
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
    }),
    [
      editsConcurrencyLimit,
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
    ],
  );

  const editVerificationSignature = formSignature({
    model_id: route.model_id,
    route_id: route.route_id,
    payload: editRoutePayload,
  });
  const editRouteVerified = verifiedEditSignature === editVerificationSignature;

  // The fields an Apply would change, `old → new`. A limit this edit does not
  // own is sent as null ("leave it"), so it is never listed as a change.
  const routeEditChanges: Change[] = (() => {
    const current: Record<string, unknown> = {
      ...route,
      upstream_provider: routePrimaryUpstreamProvider(route),
      openrouter_provider: routeOpenRouterProvider(route) || null,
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
  const editCapabilities = route.capabilities;
  const liveCapabilityDefaults = route.capabilities_baseline ?? editCapabilities;
  const hasConfiguredEffortDefault = Boolean(
    liveCapabilityDefaults?.reasoning_effort_map && !route.reasoning_effort_preset_label,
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
          route.reasoning_effort_source === 'preset' ? null : editCapabilities.reasoning_effort_map,
      })
    : emptyCapabilityDraft;
  const editCapabilitiesOverridden = Boolean(route.capabilities_overridden);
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
    if (!editCapabilitySave || !editCapabilities || !editCapabilityDefaults) {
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
            after: capabilityDefaultsLabel(route),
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
        reasoning_effort_map: route.reasoning_effort_preset_label
          ? null
          : editCapabilityDefaults.reasoning_effort_map,
      }),
    );
    setEffortRestoreChosen(false);
    setCapabilityRestoreChosen(true);
  };

  const keyProvider = useMemo(() => {
    const provider = optionFor(providerSelectBaseOptions, form.upstreamProvider);
    return provider?.key_provider ?? form.upstreamProvider;
  }, [form.upstreamProvider, providerSelectBaseOptions]);

  // Whether the provider chosen serves without a key: a custom provider
  // connected without one, even one with no route yet. A route that picks no
  // key of its own then sends none.
  const servesWithoutKey =
    optionFor(providerSelectBaseOptions, form.upstreamProvider)?.serves_without_key === true;

  const editOpenRouterRoutingOptions = useMemo(
    () => openRouterRoutingOptions(editOpenRouterSelectOptions, route.route_type === 'on_demand'),
    [route.route_type, editOpenRouterSelectOptions],
  );

  const providerSelectOptions = useMemo(() => {
    // A runtime route keeps its type, so it may only move to a provider the
    // deployment allows that type for.
    const baseOptions =
      route.source === 'runtime'
        ? providerSelectBaseOptions.filter((option) =>
            optionSupportsRouteType(option, route.route_type as ProviderRouteType),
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
  }, [route, form.baseUrl, form.upstreamProvider, providerSelectBaseOptions]);

  useEffect(() => {
    if (!keyProvider) {
      setKeyOptions([]);
      setKeysLoading(false);
      return undefined;
    }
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
  }, [keyProvider, toast]);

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

  const onUpstreamProviderChange = (upstreamProvider: string) => {
    const selected = optionFor(providerSelectOptions, upstreamProvider);
    setForm((current) => ({
      upstreamProvider,
      openRouterProvider:
        upstreamProvider === 'openrouter'
          ? current.openRouterProvider || routeOpenRouterProvider(route)
          : OPENROUTER_PROVIDER_AUTO,
      customOpenRouterProvider:
        upstreamProvider === 'openrouter' ? current.customOpenRouterProvider : '',
      openRouterSort:
        upstreamProvider === 'openrouter' ? (route.openrouter_sort ?? current.openRouterSort) : '',
      baseUrl: selected?.default_base_url || current.baseUrl,
      deploymentType: upstreamProvider === current.upstreamProvider ? current.deploymentType : null,
      apiKeyId: '',
      providerModelId:
        upstreamProvider === routePrimaryUpstreamProvider(route)
          ? (route.provider_model_id ?? current.providerModelId)
          : defaultProviderModelIdFor(upstreamProvider, selectedRoutes),
      quotaLimit: current.quotaLimit,
      concurrencyLimit: current.concurrencyLimit,
    }));
  };

  const onSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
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
    const target = route;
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
      onSaved(updated, target);
    };
    const failure = await performRouteSave(save, payload.base_url);
    if (failure && mountedRef.current) setRouteEditError(failure);
  };

  const onVerify = async () => {
    if (!editFormValid) return;
    const seq = ++verifySeqRef.current;
    const signature = editVerificationSignature;
    setVerifying(true);
    try {
      await verifyProviderRoute(route.model_id, route.route_id, editRoutePayload);
      if (!mountedRef.current || seq !== verifySeqRef.current) return;
      setVerifiedEditSignature(signature);
      toast.success('Provider route verified');
    } catch (err) {
      if (!mountedRef.current || seq !== verifySeqRef.current) return;
      setVerifiedEditSignature(null);
      toast.error(`Verify failed: ${routeErrorMessage(err)}`);
    } finally {
      if (mountedRef.current && seq === verifySeqRef.current) setVerifying(false);
    }
  };

  return (
    <div ref={overlayRef} className="fixed inset-0 !m-0 z-50 overflow-y-auto bg-black/50 px-4 py-8">
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby="edit-provider-route-title"
        tabIndex={-1}
        className="mx-auto w-full max-w-5xl rounded-lg border border-gray-200 bg-white p-4 shadow-xl focus:outline-none"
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
                {route.model_id} / {route.provider} / {routeTypeLabel(route.route_type)}
              </p>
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
                disabled={confirmationBusy || editingLeaseRoute}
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
                disabled={keysLoading || confirmationBusy}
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
              {route.nimbus_instance_id ? 'Managed instance' : 'External socket'}
              {!route.nimbus_instance_id && (
                <code className="ml-2 break-all">{route.admission_lease_socket}</code>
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
              disabled={confirmationBusy}
            />
          </div>

          <RouteDeploymentField
            id="route-deployment-type"
            value={editDeploymentType}
            onChange={(deploymentType) => setForm((current) => ({ ...current, deploymentType }))}
            disabled={confirmationBusy || editingLeaseRoute}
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
              disabled={confirmationBusy}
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
                  disabled={confirmationBusy}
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
                    disabled={confirmationBusy}
                  />
                </div>
              )}
            </div>
          )}

          {editsLocalQuota && (
            <div className="mt-3">
              <label className="text-[12px] font-medium text-gray-500" htmlFor="route-quota-limit">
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
                disabled={confirmationBusy}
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
                disabled={confirmationBusy}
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
                disabled={confirmationBusy}
                effort={{
                  mappable:
                    Boolean(selectedEffortPreset) || (route.reasoning_effort_mappable ?? true),
                  published: editEffortTargetChanged
                    ? (selectedLegacyEffort?.reasoning_efforts_published ?? null)
                    : (route.reasoning_efforts_published ?? null),
                  modelLevels: route.model_reasoning_efforts_published,
                  coverage: route.model_reasoning_coverage,
                  original: route,
                  draftLocal: editDeploymentType === 'self_hosted',
                  defaultMap: editCapabilityDefaults.reasoning_effort_map,
                  presetLabel:
                    editEffortTargetChanged && !hasConfiguredEffortDefault
                      ? selectedEffortPreset?.label
                      : route.reasoning_effort_preset_label,
                  source:
                    !editEffortMap && selectedLegacyEffort
                      ? 'configured'
                      : sameEffortMap(editEffortMap, editCapabilities?.reasoning_effort_map)
                        ? route.reasoning_effort_source
                        : undefined,
                  onRestore:
                    !effortRestoreChosen &&
                    (route.reasoning_effort_source === 'override' ||
                      (editCapabilityDraft.effortRows.length > 0 &&
                        !sameEffortMap(editEffortMap, editCapabilities.reasoning_effort_map)))
                      ? () => {
                          setEditCapabilityDraft((current) => ({ ...current, effortRows: [] }));
                          setEffortRestoreChosen(route.reasoning_effort_source === 'override');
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
                  {capabilityDefaultsLabel(route)}: {describeCapabilities(editCapabilityDefaults)}
                </span>
                {(!editCapabilityDraftIsDefaults ||
                  (editCapabilitiesOverridden && !capabilityRestoreChosen)) && (
                  <button
                    type="button"
                    onClick={restoreCapabilityDefaults}
                    disabled={confirmationBusy}
                    className="rounded px-1 font-medium text-gray-900 hover:bg-gray-100 disabled:opacity-50"
                  >
                    Restore defaults
                  </button>
                )}
              </div>
            </div>
          )}

          <EditBar
            target={`${route.model_id} / ${route.provider}`}
            changeCount={editChangeCount}
            onCancel={onClose}
            leading={
              <button
                type="button"
                onClick={onVerify}
                disabled={verifying || confirmationBusy || !editFormValid}
                className={
                  editRouteVerified
                    ? 'rounded-md border border-emerald-600 bg-emerald-600 px-4 py-2 text-[13px] font-medium text-white transition hover:bg-emerald-500 disabled:cursor-not-allowed disabled:opacity-40'
                    : 'rounded-md border border-gray-200 bg-white px-4 py-2 text-[13px] font-medium text-gray-700 transition hover:bg-gray-50 disabled:cursor-not-allowed disabled:opacity-40'
                }
              >
                {verifying ? 'Verifying…' : editRouteVerified ? 'Verified' : 'Verify'}
              </button>
            }
            busy={confirmationBusy}
            error={routeEditError}
            blocked={editCapabilitiesInvalid ? CAPABILITY_FIELDS_INVALID : null}
            submit
          />
        </form>
      </div>
    </div>
  );
}
