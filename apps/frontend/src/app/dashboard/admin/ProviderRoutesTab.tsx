'use client';

import dynamic from 'next/dynamic';
import { useRouter } from 'next/navigation';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import { useAccountToast } from '@/lib/hooks/useAccountToast';
import {
  OffloadRoute,
  OpenRouterProviderOption,
  ProviderRoute,
  ProviderRouteOption,
  RouteWeight,
  SwitchableRouteStrategy,
  clearRouteWeight,
  deleteProviderRoute,
  deleteProviderRouteCandidate,
  listModelProviderRoutes,
  listOffloadRoutes,
  listProviderRoutes,
  listRouteWeights,
  removeProviderRoute,
  setRouteWeight,
  updateProviderRouteBatch,
  updateProviderRouteCandidate,
  updateProviderRouteState,
  updateProviderRouteStrategy,
} from '@/lib/api/admin';
import { EditBar } from '@/components/features/admin/confirm/EditBar';
import {
  ReauthPassword,
  useConfirmsWithoutPassword,
} from '@/components/features/admin/confirm/ReauthPassword';
import { useSpendAdminSso } from '@/components/features/admin/confirm/adminSsoReauth';
import { useConfirmAction } from '@/components/features/admin/confirm/useConfirmAction';
import { writeEach } from '@/components/features/admin/confirm/writeEach';
import { Select } from '@/components/ui/Select';
import { saveNimbusModel, type NimbusInstances } from '@/lib/api/nimbus';

import { CreateProviderRouteDialog, type PerformRouteSave } from './CreateProviderRouteDialog';
import { DecisionDisclosure } from './DecisionTimeline';
import { EditProviderRouteDialog } from './EditProviderRouteDialog';
import { NimbusLocalEngines, useNimbusModel } from './NimbusLocalEngines';
import {
  NimbusRemoteSettings,
  readNimbusPolicy,
  remoteDraft,
  type RemoteDraft,
} from './NimbusRemoteSettings';
import { OffloadRoutePanel, type OffloadQueueInfo } from './OffloadRoutePanel';
import { capabilityDefaultsLabel, describeCapabilities } from './RouteCapabilityFields';
import {
  EMPTY_PROVIDER_ROUTES,
  HELD_FOR_DRAFTS,
  STRATEGY_LABELS,
  asksForConfirmation,
  batchTitle,
  canEditConcurrencyLimit,
  catalogRouterHeld,
  catalogRouterNote,
  formatRouteQuotaValue,
  formatWeight,
  inactiveRouteTitle,
  isSwitchableRouteStrategy,
  keyLabel,
  openRouterProviderOptionsFor,
  overrideNotApplied,
  parseWeightDraft,
  primaryProviderOptions,
  routeErrorMessage,
  routeKey,
  routeLimitLabel,
  routeQuotaCurrentLimit,
  routeQuotaResetLabel,
  routeQuotaUsedPercent,
  routeTypeLabel,
  routeWeightKey,
  sourceLabel,
  usesNimbusAdmission,
  withModelLevels,
} from './providerRouteHelpers';
import {
  openRouterProviderLabel,
  providerLabel,
  routeOpenRouterProvider,
  routePrimaryProvider,
  routePrimaryUpstreamProvider,
  routeTargetLabel,
} from './routeTargetLabel';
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

/**
 * Routing → Routes: each model's routes, and everything about one route --
 * its target, its weight and what it accepts. `initialModel` (the page's
 * `?model=`, as a model's card on Models links it) names the model it opens
 * on; without one, or when the gateway lists no such model, it opens on the
 * first.
 */
export function ProviderRoutesTab({ initialModel = '' }: { initialModel?: string } = {}) {
  const router = useRouter();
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
  const [selectedModel, setSelectedModel] = useState('');
  // The model a link asked for, chosen by the first load that succeeds.
  const requestedModel = useRef(initialModel.trim());
  // One the link asked for that the gateway does not list, said until another is chosen.
  const [unlistedModel, setUnlistedModel] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [editingRoute, setEditingRoute] = useState<ProviderRoute | null>(null);
  const [addingRoute, setAddingRoute] = useState(false);
  const [creatingModel, setCreatingModel] = useState(false);
  const createTriggerRef = useRef<HTMLElement | null>(null);
  const editTriggerRef = useRef<HTMLElement | null>(null);
  const confirmation = useConfirmAction();
  const { perform: confirmPerform, request: confirmRequest } = confirmation;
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
  const modelRoutes = useMemo(
    () =>
      routes.filter(
        (route) =>
          route.model_id === selectedModel &&
          !nimbus.data?.model.engines.some((engine) => engine.route_id === route.route_id),
      ),
    [routes, selectedModel, nimbus.data?.model.engines],
  );
  // Removed catalog routes still reserve their IDs and identify catalog models.
  // Keep them for creation and deletion checks, not in the routing controls.
  const selectedRoutes = useMemo(
    () => modelRoutes.filter((route) => !route.removed),
    [modelRoutes],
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
    () => openRouterProviderOptionsFor(providerOptions, openRouterProviderOptions),
    [openRouterProviderOptions, providerOptions],
  );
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

  const addProviderDisabled =
    !selectedModel || loading || providerOptions.length === 0 || confirmation.busy;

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

  const dropConcurrencyDraft = useCallback((key: string) => {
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
  }, []);

  // Drafts belong to the model they were made for. The model can only switch
  // once none of them is a change, so this drops nothing unsaved.
  const resetInlineDrafts = useCallback(() => {
    setDraftStrategy(null);
    setCloudDraft(null);
    setStrategyError(null);
    setDraftWeights({});
    setWeightsError(null);
    setDraftConcurrencyLimits({});
    setConcurrencyErrors({});
  }, []);

  const refreshAfterRouteChange = useCallback(() => {
    void listRouteWeights()
      .then(setRouteWeights)
      .catch(() => undefined);
    void loadOffloadRoutes();
  }, [loadOffloadRoutes]);

  const openAddForm = (trigger?: HTMLElement | null) => {
    createTriggerRef.current =
      trigger ?? (document.activeElement instanceof HTMLElement ? document.activeElement : null);
    setAddingRoute(true);
    setCreatingModel(false);
    setEditingRoute(null);
  };

  const openCreateModelForm = (trigger?: HTMLElement | null) => {
    createTriggerRef.current =
      trigger ?? (document.activeElement instanceof HTMLElement ? document.activeElement : null);
    setCreatingModel(true);
    setAddingRoute(false);
    setEditingRoute(null);
  };

  const closeRouteEdit = useCallback(() => {
    if (confirmation.busy) return;
    setEditingRoute(null);
  }, [confirmation.busy]);

  const closeCreateForm = useCallback(() => {
    if (confirmation.busy) return;
    setAddingRoute(false);
    setCreatingModel(false);
  }, [confirmation.busy]);

  /**
   * Save a route, with `save(password)` making the write. When the gateway asks
   * the administrator to confirm -- the route would send the provider's stored
   * keys to a host, port or scheme none of its routes uses, or `prompt` says
   * what else the save changes -- the dialog asks for the password, or the
   * code or single sign-on the account confirms with, and saves again with the
   * answer; its failures stay in the dialog. Resolves to why the first save
   * failed otherwise, as `confirmation.perform` does.
   */
  const performRouteSave: PerformRouteSave = useCallback(
    async (save, baseUrl, prompt) => {
      let asked = false;
      const failure = await confirmPerform({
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
      confirmRequest({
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
    },
    [confirmPerform, confirmRequest, confirmsWithoutPassword, spendSso],
  );

  const handleRouteSaved = useCallback(
    (updated: ProviderRoute, target: ProviderRoute) => {
      if (updated.endpoint_id !== target.endpoint_id) refreshAfterRouteChange();
      updateRoute(updated);
      dropConcurrencyDraft(routeKey(target));
      dropConcurrencyDraft(routeKey(updated));
      setEditingRoute(null);
      toast.success('Provider route updated');
    },
    [dropConcurrencyDraft, refreshAfterRouteChange, toast, updateRoute],
  );

  const handleRouteCreated = useCallback(
    (created: ProviderRoute, isNewModel: boolean) => {
      setRoutes((current) => [...withModelLevels(current, created), created]);
      if (isNewModel) {
        router.refresh();
        setSelectedModel(created.model_id);
        setUnlistedModel(null);
        resetInlineDrafts();
      }
      setAddingRoute(false);
      setCreatingModel(false);
      toast.success(isNewModel ? 'Model created' : 'Provider route added');
    },
    [resetInlineDrafts, router, toast],
  );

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

  // Both weighted Nimbus pools share one draft. An invalid draft counts as a
  // change so Save can say what to fix.
  const weightEditableRoutes = isRoutewise
    ? EMPTY_PROVIDER_ROUTES
    : isNimbus
      ? [
          ...(nimbusShowLocalWeights ? nimbusLocalRoutes : []),
          ...(nimbusUsesRoutewise ? [] : nimbusRemoteRoutes),
        ]
      : selectedRoutes;
  const weightChanges = weightEditableRoutes.flatMap((route) => {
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
      (route) => canEditConcurrencyLimit(route) && concurrencyDraftFor(route).changed,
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

  // Weight writes return a weight row without the updated reasoning coverage.
  // Refresh only this model, including after a partially successful bulk save.
  const refreshCoverage = async (model: string) => {
    try {
      const { routes } = await listModelProviderRoutes(model);
      replaceModelRoutes(model, routes);
    } catch {
      toast.error('Could not refresh reasoning coverage. Reload before editing mappings.');
    }
  };

  const confirmDeleteRoute = (route: ProviderRoute) => {
    if (selectedOffload?.route_id === route.route_id) {
      toast.error(
        `${route.route_id} is this model's offload route. Clear the offload route first, then delete it.`,
      );
      return;
    }
    const runtime = route.source === 'runtime';
    const lastRoute = selectedRoutes.length === 1;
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
    // Deleting a catalog model's last route removes the model and its access
    // rules, even if the only remaining route was added at runtime.
    const removesModel =
      (lastRoute && modelRoutes.some((item) => item.source !== 'runtime')) ||
      catalogRemovalAsked.current.has(route.model_id);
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
                : 'This route stops serving now and stays deleted after restarts. You cannot undo this here. To pause traffic temporarily, use Disable instead.'}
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
          dropWeightDraft(weightKeyFor(route));
          dropConcurrencyDraft(key);
          toast.success(
            // The gateway's answer, not the console's view, says whether the model went.
            removesModel && updated.routes.length === 0
              ? 'Model removed from the configuration'
              : 'Provider route deleted',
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

  // Disable, Enable and a weight Reset act on the click: each is undone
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
      (item) => routeKey(item) !== routeKey(route) && item.batch_allowed,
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
            !nimbusLocalRoutes.some((route) => !route.disabled && effectiveWeightFor(route) > 0)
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
    // Disabled by its flag, or by a weight of 0 (how Disable worked
    // before the flag): either way routing sends it nothing.
    const routeDisabled = route.disabled === true || effectiveWeight <= 0;
    // A weight of 0 from the model catalog is not something Enable can undo.
    const canEnableRoute = route.disabled === true || routeWeight?.override_weight === 0;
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
            {options.metricColumn === 'limit' ? (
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
            {routeDisabled && (
              <span
                className="inline-flex rounded bg-gray-100 px-1.5 py-0.5 text-[11px] font-medium text-gray-600"
                title={inactiveRouteTitle(route, options.metricColumn === 'weight')}
              >
                Disabled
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
                overrideNotApplied(route)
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
            onClick={(event) => {
              editTriggerRef.current = event.currentTarget;
              setEditingRoute(route);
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
          {!routeDisabled && (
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
        </div>
      </div>
    );
  };

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div className="flex w-full flex-col gap-1 sm:w-auto sm:flex-row sm:items-center sm:gap-3">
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
            className="w-full max-w-sm sm:w-60"
          />
        </div>
        <div className="flex flex-wrap items-end gap-2">
          {loading && (
            <span className="h-4 w-4 animate-spin rounded-full border-2 border-gray-200 border-t-gray-900" />
          )}
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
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
              className={`${catalogRouter ? 'w-44' : 'w-32'} font-medium ${
                strategyChanged ? '!border-amber-400' : ''
              }`}
            />
          </div>
          {!showNimbus && (
            <button
              type="button"
              onClick={(event) => openAddForm(event.currentTarget)}
              disabled={addProviderDisabled}
              className="inline-flex h-9 items-center rounded-lg border border-gray-900 bg-gray-900 px-3 text-[13px] font-medium text-white hover:bg-gray-700 disabled:cursor-not-allowed disabled:opacity-40"
            >
              Add provider
            </button>
          )}
          <button
            type="button"
            onClick={(event) => openCreateModelForm(event.currentTarget)}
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
                onClick={(event) => openAddForm(event.currentTarget)}
                disabled={addProviderDisabled}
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
        <CreateProviderRouteDialog
          key={creatingModel ? 'create-model' : `add-route:${selectedModel}`}
          mode={creatingModel ? 'model' : 'route'}
          selectedModel={selectedModel}
          models={models}
          modelRoutes={modelRoutes}
          selectedRoutes={selectedRoutes}
          strategy={strategy}
          isNimbus={isNimbus}
          usesRoutewise={usesRoutewise}
          catalogRouter={catalogRouter}
          providerOptions={providerOptions}
          providerSelectBaseOptions={providerSelectBaseOptions}
          openRouterProviderOptions={openRouterProviderOptions}
          confirmationBusy={confirmation.busy}
          confirmationOpen={confirmation.open}
          restoreFocusRef={createTriggerRef}
          performRouteSave={performRouteSave}
          onClose={closeCreateForm}
          onCreated={handleRouteCreated}
        />
      )}

      {editingRoute && (
        <EditProviderRouteDialog
          key={routeKey(editingRoute)}
          route={editingRoute}
          selectedRoutes={selectedRoutes}
          providerOptions={providerOptions}
          providerSelectBaseOptions={providerSelectBaseOptions}
          openRouterProviderOptions={openRouterProviderOptions}
          confirmationBusy={confirmation.busy}
          confirmationOpen={confirmation.open}
          restoreFocusRef={editTriggerRef}
          performRouteSave={performRouteSave}
          onClose={closeRouteEdit}
          onSaved={handleRouteSaved}
        />
      )}

      {/* Last, so it stacks over the dialog whose action it confirms. */}
      {confirmation.dialog}
    </div>
  );
}
