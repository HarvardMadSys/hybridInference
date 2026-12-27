'use client';

import dynamic from 'next/dynamic';
import { useRouter } from 'next/navigation';
import { memo, useCallback, useEffect, useMemo, useRef, useState, type ComponentType } from 'react';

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
  listProviderKeys,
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

import type {
  CreateProviderRouteDialogProps,
  PerformRouteSave,
  PrefetchedProviderKeys,
} from './CreateProviderRouteDialog';
import type { EditProviderRouteDialogProps } from './EditProviderRouteDialog';
import { DecisionDisclosure } from './DecisionTimeline';
import { NimbusLocalEngines, useNimbusModel } from './NimbusLocalEngines';
import {
  NimbusRemoteSettings,
  readNimbusPolicy,
  remoteDraft,
  type RemoteDraft,
} from './NimbusRemoteSettings';
import { OffloadRoutePanel, type OffloadQueueInfo } from './OffloadRoutePanel';
import { ProviderRouteRow, parseConcurrencyDraft } from './ProviderRouteRow';
import {
  EMPTY_PROVIDER_ROUTES,
  HELD_FOR_DRAFTS,
  STRATEGY_LABELS,
  asksForConfirmation,
  canEditConcurrencyLimit,
  catalogRouterHeld,
  catalogRouterNote,
  createProviderOptionsFor,
  formatWeight,
  isSwitchableRouteStrategy,
  openRouterProviderOptionsFor,
  optionFor,
  parseWeightDraft,
  primaryProviderOptions,
  routeErrorMessage,
  routeKey,
  routeWeightKey,
  usesNimbusAdmission,
  withModelLevels,
} from './providerRouteHelpers';
import { routePrimaryUpstreamProvider, routeTargetLabel } from './routeTargetLabel';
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

// Route dialogs pull in RouteCapabilityFields, RouteDeploymentField and validation
// code that the table does not need until an administrator opens one. Load them via
// direct dynamic import() with a module-level cache rather than React.lazy/Suspense
// (next/dynamic) so the first open avoids React 18's 300ms Suspense fallback throttle
// while keeping the dialogs code-split out of the initial /dashboard/admin/routing chunk.
let cachedCreateDialog: ComponentType<CreateProviderRouteDialogProps> | null = null;
let createDialogPromise: Promise<ComponentType<CreateProviderRouteDialogProps>> | null = null;
let cachedEditDialog: ComponentType<EditProviderRouteDialogProps> | null = null;
let editDialogPromise: Promise<ComponentType<EditProviderRouteDialogProps>> | null = null;

function loadCreateProviderRouteDialog(): Promise<ComponentType<CreateProviderRouteDialogProps>> {
  if (cachedCreateDialog) return Promise.resolve(cachedCreateDialog);
  createDialogPromise ??= import('./CreateProviderRouteDialog')
    .then((m) => {
      cachedCreateDialog = m.CreateProviderRouteDialog;
      return cachedCreateDialog;
    })
    .catch((err) => {
      createDialogPromise = null;
      throw err;
    });
  return createDialogPromise;
}

function loadEditProviderRouteDialog(): Promise<ComponentType<EditProviderRouteDialogProps>> {
  if (cachedEditDialog) return Promise.resolve(cachedEditDialog);
  editDialogPromise ??= import('./EditProviderRouteDialog')
    .then((m) => {
      cachedEditDialog = m.EditProviderRouteDialog;
      return cachedEditDialog;
    })
    .catch((err) => {
      editDialogPromise = null;
      throw err;
    });
  return editDialogPromise;
}

function preloadCreateDialogQuiet() {
  void loadCreateProviderRouteDialog().catch(() => undefined);
}

function preloadEditDialogQuiet() {
  void loadEditProviderRouteDialog().catch(() => undefined);
}

/** Preload the lazy route dialog chunks (used by tests to avoid async first-open waits). */
export function preloadRouteDialogs() {
  return Promise.all([loadCreateProviderRouteDialog(), loadEditProviderRouteDialog()]);
}

const SWITCHABLE_STRATEGY_OPTIONS = [
  { value: 'nimbus', label: 'Nimbus' },
  { value: 'routewise', label: STRATEGY_LABELS.routewise },
  { value: 'fixed', label: STRATEGY_LABELS.fixed },
];

function prefetchProviderKeys(provider: string): PrefetchedProviderKeys | null {
  if (!provider) return null;
  const promise = listProviderKeys(provider);
  // Prevent unhandled rejections if the dialog closes before consuming the prefetch.
  void promise.catch(() => undefined);
  return { provider, promise };
}

const MemoOffloadRoutePanel = memo(OffloadRoutePanel);

function DecisionsLoading() {
  return <div className="h-[280px] animate-pulse rounded-lg bg-gray-50" />;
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
  const [editKeysPrefetch, setEditKeysPrefetch] = useState<PrefetchedProviderKeys | null>(null);
  const [addingRoute, setAddingRoute] = useState(false);
  const [creatingModel, setCreatingModel] = useState(false);
  const [createKeysPrefetch, setCreateKeysPrefetch] = useState<PrefetchedProviderKeys | null>(null);
  const [CreateDialogComponent, setCreateDialogComponent] =
    useState<ComponentType<CreateProviderRouteDialogProps> | null>(() => cachedCreateDialog);
  const [EditDialogComponent, setEditDialogComponent] =
    useState<ComponentType<EditProviderRouteDialogProps> | null>(() => cachedEditDialog);
  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);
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
  const modelSelectOptions = useMemo(
    () => models.map((model) => ({ value: model, label: model })),
    [models],
  );
  // Dynamic Nimbus routes are managed as engine rows, even when inactive.
  // Hide their active routing projection from generic route actions.
  // Key by the sorted/joined IDs so empty-engine Nimbus polls never churn modelRoutes.
  const nimbusEngineRouteIdsKey =
    nimbus.data?.model.engines.map((engine) => engine.route_id).join('\u0000') ?? '';
  const modelRoutes = useMemo(() => {
    const hidden = nimbusEngineRouteIdsKey
      ? new Set(nimbusEngineRouteIdsKey.split('\u0000'))
      : null;
    return routes.filter(
      (route) => route.model_id === selectedModel && (!hidden || !hidden.has(route.route_id)),
    );
  }, [routes, selectedModel, nimbusEngineRouteIdsKey]);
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
  const offloadRouteLabel = useCallback(
    (route: ProviderRoute) =>
      `${routeTargetLabel(route, providerSelectBaseOptions, openRouterSelectOptions)} (${
        route.endpoint_id
      })`,
    [openRouterSelectOptions, providerSelectBaseOptions],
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

  const ensureCreateDialogLoaded = useCallback(
    (keysPrefetch: PrefetchedProviderKeys | null) => {
      if (cachedCreateDialog) {
        setCreateDialogComponent(() => cachedCreateDialog);
        return;
      }
      void loadCreateProviderRouteDialog()
        .then((Loaded) => {
          if (mountedRef.current) setCreateDialogComponent(() => Loaded);
        })
        .catch((err) => {
          if (!mountedRef.current) return;
          setAddingRoute(false);
          setCreatingModel(false);
          setCreateKeysPrefetch((current) => (current === keysPrefetch ? null : current));
          toast.error(`Failed to load route dialog: ${routeErrorMessage(err)}`);
        });
    },
    [toast],
  );

  const openAddForm = useCallback(() => {
    const firstProvider = createProviderOptionsFor(
      providerSelectBaseOptions,
      'on_demand',
      modelRoutes,
    )[0];
    const keyProvider = firstProvider ? (firstProvider.key_provider ?? firstProvider.provider) : '';
    const keysPrefetch = prefetchProviderKeys(keyProvider);
    setCreateKeysPrefetch(keysPrefetch);
    setAddingRoute(true);
    setCreatingModel(false);
    setEditingRoute(null);
    setEditKeysPrefetch(null);
    ensureCreateDialogLoaded(keysPrefetch);
  }, [ensureCreateDialogLoaded, modelRoutes, providerSelectBaseOptions]);

  const openCreateModelForm = useCallback(() => {
    const firstProvider = createProviderOptionsFor(
      providerSelectBaseOptions,
      'on_demand',
      EMPTY_PROVIDER_ROUTES,
    )[0];
    const keyProvider = firstProvider ? (firstProvider.key_provider ?? firstProvider.provider) : '';
    const keysPrefetch = prefetchProviderKeys(keyProvider);
    setCreateKeysPrefetch(keysPrefetch);
    setCreatingModel(true);
    setAddingRoute(false);
    setEditingRoute(null);
    setEditKeysPrefetch(null);
    ensureCreateDialogLoaded(keysPrefetch);
  }, [ensureCreateDialogLoaded, providerSelectBaseOptions]);

  const handleEditRoute = useCallback(
    (route: ProviderRoute) => {
      const targetKey = routeKey(route);
      const upstreamProvider = routePrimaryUpstreamProvider(route);
      const keyProvider =
        optionFor(providerSelectBaseOptions, upstreamProvider)?.key_provider ?? upstreamProvider;
      const keysPrefetch = prefetchProviderKeys(keyProvider);
      setEditKeysPrefetch(keysPrefetch);
      setEditingRoute(route);
      setAddingRoute(false);
      setCreatingModel(false);
      setCreateKeysPrefetch(null);
      if (cachedEditDialog) {
        setEditDialogComponent(() => cachedEditDialog);
      } else {
        void loadEditProviderRouteDialog()
          .then((Loaded) => {
            if (mountedRef.current) setEditDialogComponent(() => Loaded);
          })
          .catch((err) => {
            if (!mountedRef.current) return;
            setEditingRoute((current) =>
              current && routeKey(current) === targetKey ? null : current,
            );
            setEditKeysPrefetch((current) => (current === keysPrefetch ? null : current));
            toast.error(`Failed to load route editor: ${routeErrorMessage(err)}`);
          });
      }
    },
    [providerSelectBaseOptions, toast],
  );

  const closeRouteEdit = useCallback(() => {
    if (confirmation.busy) return;
    setEditingRoute(null);
    setEditKeysPrefetch(null);
  }, [confirmation.busy]);

  const closeCreateForm = useCallback(() => {
    if (confirmation.busy) return;
    setAddingRoute(false);
    setCreatingModel(false);
    setCreateKeysPrefetch(null);
  }, [confirmation.busy]);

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
  }, [
    closeCreateForm,
    closeRouteEdit,
    confirmation.busy,
    confirmation.open,
    createFormOpen,
    editingRoute,
  ]);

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
      setEditKeysPrefetch(null);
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
      setCreateKeysPrefetch(null);
      toast.success(isNewModel ? 'Model created' : 'Provider route added');
    },
    [resetInlineDrafts, router, toast],
  );

  const weightKeyFor = (route: ProviderRoute) =>
    routeWeightKey({ model_id: route.model_id, endpoint_id: route.endpoint_id });
  const effectiveWeightFor = (route: ProviderRoute) =>
    routeWeightByKey.get(weightKeyFor(route))?.effective_weight ?? route.effective_weight;
  const dropWeightDraft = useCallback((key: string) => {
    setDraftWeights((current) => {
      if (!(key in current)) return current;
      const next = { ...current };
      delete next[key];
      return next;
    });
  }, []);

  const handleDraftWeightChange = useCallback(
    (weightKey: string, effectiveWeight: number, value: string) => {
      // Typed back to the effective weight, it is no draft: a refresh (a Reset, say) shows through.
      setDraftWeights((current) => {
        if (value === formatWeight(effectiveWeight)) {
          if (!(weightKey in current)) return current;
          const next = { ...current };
          delete next[weightKey];
          return next;
        }
        if (current[weightKey] === value) return current;
        return { ...current, [weightKey]: value };
      });
    },
    [],
  );

  const handleDraftConcurrencyChange = useCallback(
    (key: string, savedLimit: number | null | undefined, value: string) => {
      // Typed back to what is saved, it is no draft: a refresh of the saved limit shows through.
      setDraftConcurrencyLimits((current) => {
        if (value === String(savedLimit ?? '')) {
          if (!(key in current)) return current;
          const next = { ...current };
          delete next[key];
          return next;
        }
        if (current[key] === value) return current;
        return { ...current, [key]: value };
      });
    },
    [],
  );

  // Both weighted Nimbus pools share one draft. An invalid draft counts as a
  // change so Save can say what to fix.
  const weightEditableRoutes = useMemo(
    () =>
      isRoutewise
        ? EMPTY_PROVIDER_ROUTES
        : isNimbus
          ? [
              ...(nimbusShowLocalWeights ? nimbusLocalRoutes : []),
              ...(nimbusUsesRoutewise ? [] : nimbusRemoteRoutes),
            ]
          : selectedRoutes,
    [
      isNimbus,
      isRoutewise,
      nimbusLocalRoutes,
      nimbusRemoteRoutes,
      nimbusShowLocalWeights,
      nimbusUsesRoutewise,
      selectedRoutes,
    ],
  );
  const weightChanges = useMemo(
    () =>
      weightEditableRoutes.flatMap((route) => {
        const key = routeWeightKey({ model_id: route.model_id, endpoint_id: route.endpoint_id });
        const draft = draftWeights[key];
        if (draft === undefined) return [];
        const before = routeWeightByKey.get(key)?.effective_weight ?? route.effective_weight;
        const parsed = parseWeightDraft(draft);
        if (parsed !== null && parsed === before) return [];
        return [{ route, key, before, parsed }];
      }),
    [draftWeights, routeWeightByKey, weightEditableRoutes],
  );
  const changedWeightKeys: ReadonlySet<string> = useMemo(
    () => new Set(weightChanges.map((change) => change.key)),
    [weightChanges],
  );

  // A runtime OpenRouter concurrency limit, edited in its own row.
  const limitsChanged = useMemo(
    () =>
      usesRoutewise &&
      selectedRoutes.some(
        (route) =>
          canEditConcurrencyLimit(route) &&
          parseConcurrencyDraft(route.concurrency_limit, draftConcurrencyLimits[routeKey(route)])
            .changed,
      ),
    [draftConcurrencyLimits, selectedRoutes, usesRoutewise],
  );

  const weightsChanged = weightChanges.length > 0;
  const nimbusLocalChanged = useMemo(
    () => isNimbus && weightChanges.some(({ route }) => usesNimbusAdmission(route)),
    [isNimbus, weightChanges],
  );
  const nimbusRemoteChanged = useMemo(
    () =>
      nimbusUsesRoutewise
        ? limitsChanged
        : isNimbus && weightChanges.some(({ route }) => !usesNimbusAdmission(route)),
    [isNimbus, limitsChanged, nimbusUsesRoutewise, weightChanges],
  );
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
  const confirmResetYaml = useCallback(
    (route: ProviderRoute) =>
      confirmRequest({
        title: `Reset ${route.model_id} / ${route.provider}?`,
        body: (
          <p>
            The changes made in the console are removed, and the route goes back to the values in
            the model catalog.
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
      }),
    [confirmRequest, toast, updateRoute],
  );

  // Weight writes return a weight row without the updated reasoning coverage.
  // Refresh only this model, including after a partially successful bulk save.
  const refreshCoverage = useCallback(
    async (model: string) => {
      try {
        const { routes } = await listModelProviderRoutes(model);
        replaceModelRoutes(model, routes);
      } catch {
        toast.error('Could not refresh reasoning coverage. Reload before editing mappings.');
      }
    },
    [replaceModelRoutes, toast],
  );

  const confirmDeleteRoute = useCallback(
    (route: ProviderRoute) => {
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
      confirmRequest({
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
            {removesModel ? (
              <ReauthPassword valueRef={deletePassword} label="Your password" />
            ) : null}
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
            dropWeightDraft(
              routeWeightKey({ model_id: route.model_id, endpoint_id: route.endpoint_id }),
            );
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
    },
    [
      cloudDraft,
      confirmRequest,
      confirmsWithoutPassword,
      dropConcurrencyDraft,
      dropWeightDraft,
      dynamicEngineCount,
      editingEngine,
      modelRoutes,
      models,
      refreshAfterRouteChange,
      replaceModelRoutes,
      resetInlineDrafts,
      selectedOffload,
      selectedRoutes,
      spendSso,
      toast,
    ],
  );

  // Disable, Enable and a weight Reset act on the click: each is undone
  // from the same row. A failure shows in a toast.
  const setRouteDisabled = useCallback(
    async (route: ProviderRoute, disabled: boolean) => {
      const failure = await confirmPerform({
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
    },
    [confirmPerform, refreshAfterRouteChange, toast, updateRoute],
  );

  // Allow or forbid batch work on a route, or let it follow its locality
  // (null). Acts on the click, as Disable does, unless it would leave the model
  // with no route batch work may use: its queued batch requests would then fail.
  const setRouteBatch = useCallback(
    (route: ProviderRoute, allowed: boolean | null) => {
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
        confirmRequest({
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
      void confirmPerform({ run: write }).then((failure) => {
        if (failure) toast.error(`Batch change failed: ${failure}`);
      });
    },
    [confirmPerform, confirmRequest, selectedRoutes, toast, updateRoute],
  );

  // The runtime override goes, and the route is back on its configured weight.
  const resetWeight = useCallback(
    async (route: ProviderRoute) => {
      const key = routeWeightKey({ model_id: route.model_id, endpoint_id: route.endpoint_id });
      const effectiveBefore = routeWeightByKey.get(key)?.effective_weight ?? route.effective_weight;
      const failure = await confirmPerform({
        run: async () => {
          setSavingWeightKey(key);
          try {
            const updated = await clearRouteWeight(route.model_id, route.endpoint_id);
            replaceRouteWeight(updated);
            dropWeightDraft(key);
            if (
              route.model_reasoning_coverage &&
              (effectiveBefore === 0 || updated.effective_weight === 0)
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
    },
    [
      confirmPerform,
      dropWeightDraft,
      loadOffloadRoutes,
      refreshCoverage,
      replaceRouteWeight,
      routeWeightByKey,
      toast,
    ],
  );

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
  const discardConcurrencyLimit = useCallback(
    (route: ProviderRoute) => {
      if (confirmation.busy) return;
      dropConcurrencyDraft(routeKey(route));
    },
    [confirmation.busy, dropConcurrencyDraft],
  );

  const saveConcurrencyLimit = useCallback(
    async (route: ProviderRoute, draft: string | undefined) => {
      const key = routeKey(route);
      const { changed, parsed } = parseConcurrencyDraft(route.concurrency_limit, draft);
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
      const failure = await confirmPerform({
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
    },
    [confirmPerform, dropConcurrencyDraft, toast, updateRoute],
  );

  const editingRouteKey = editingRoute ? routeKey(editingRoute) : null;

  const renderRouteRow = (
    route: ProviderRoute,
    columns: string,
    showCandidate: boolean,
    metricColumn: 'none' | 'limit' | 'weight',
  ) => {
    const key = routeKey(route);
    const weightKey = routeWeightKey({
      model_id: route.model_id,
      endpoint_id: route.endpoint_id,
    });
    return (
      <ProviderRouteRow
        key={key}
        route={route}
        columns={columns}
        showCandidate={showCandidate}
        metricColumn={metricColumn}
        providerSelectBaseOptions={providerSelectBaseOptions}
        openRouterSelectOptions={openRouterSelectOptions}
        routeWeight={routeWeightByKey.get(weightKey)}
        draftWeightRaw={draftWeights[weightKey]}
        weightChanged={changedWeightKeys.has(weightKey)}
        draftConcurrencyRaw={draftConcurrencyLimits[key]}
        concurrencyError={concurrencyErrors[key] ?? null}
        isSavingConcurrency={confirmation.savingKey === `${route.endpoint_id} concurrency limit`}
        isEditing={editingRouteKey === key}
        isSavingWeight={savingWeightKey === weightKey}
        isToggling={togglingKey === key}
        isDeleting={deletingKey === key}
        isResetting={resettingKey === key}
        isBatchBusy={batchKey === key}
        confirmationBusy={confirmation.busy}
        offload={selectedOffload?.route_id === route.route_id ? selectedOffload : null}
        onDraftWeightChange={handleDraftWeightChange}
        onResetWeight={resetWeight}
        onDraftConcurrencyChange={handleDraftConcurrencyChange}
        onDiscardConcurrencyLimit={discardConcurrencyLimit}
        onSaveConcurrencyLimit={saveConcurrencyLimit}
        onEdit={handleEditRoute}
        onEditPrefetch={preloadEditDialogQuiet}
        onToggleState={setRouteDisabled}
        onToggleBatch={setRouteBatch}
        onResetYaml={confirmResetYaml}
        onDelete={confirmDeleteRoute}
      />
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
              setEditKeysPrefetch(null);
              setAddingRoute(false);
              setCreatingModel(false);
              setCreateKeysPrefetch(null);
            }}
            options={modelSelectOptions}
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
                  : SWITCHABLE_STRATEGY_OPTIONS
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
              onClick={openAddForm}
              onPointerEnter={preloadCreateDialogQuiet}
              onFocus={preloadCreateDialogQuiet}
              disabled={addProviderDisabled}
              className="inline-flex h-9 items-center rounded-lg border border-gray-900 bg-gray-900 px-3 text-[13px] font-medium text-white hover:bg-gray-700 disabled:cursor-not-allowed disabled:opacity-40"
            >
              Add provider
            </button>
          )}
          <button
            type="button"
            onClick={openCreateModelForm}
            onPointerEnter={preloadCreateDialogQuiet}
            onFocus={preloadCreateDialogQuiet}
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
        <MemoOffloadRoutePanel
          modelId={selectedModel}
          routes={selectedRoutes}
          offload={selectedOffload}
          queue={offloadQueue}
          editable={isFixed}
          loadError={offloadLoadError}
          routeLabel={offloadRouteLabel}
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
                    renderRouteRow(
                      route,
                      nimbusLocalGridColumns,
                      false,
                      nimbusShowLocalWeights ? 'weight' : 'none',
                    ),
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
                onPointerEnter={preloadCreateDialogQuiet}
                onFocus={preloadCreateDialogQuiet}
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
                    renderRouteRow(route, gridColumns, true, usesRoutewise ? 'limit' : 'weight'),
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
              renderRouteRow(route, gridColumns, true, isRoutewise ? 'limit' : 'weight'),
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

      {createFormOpen && CreateDialogComponent && (
        <CreateDialogComponent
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
          initialKeysFetch={createKeysPrefetch}
          performRouteSave={performRouteSave}
          onClose={closeCreateForm}
          onCreated={handleRouteCreated}
        />
      )}

      {editingRoute && EditDialogComponent && (
        <EditDialogComponent
          key={routeKey(editingRoute)}
          route={editingRoute}
          selectedRoutes={selectedRoutes}
          providerOptions={providerOptions}
          providerSelectBaseOptions={providerSelectBaseOptions}
          openRouterProviderOptions={openRouterProviderOptions}
          confirmationBusy={confirmation.busy}
          initialKeysFetch={editKeysPrefetch}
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
