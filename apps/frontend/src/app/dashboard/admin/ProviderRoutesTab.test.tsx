// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { SiteConfigProvider } from '@/components/providers/SiteConfigProvider';
import { buildTimeSiteConfig } from '@/config/site-config';
import { ProviderRoutesTab } from './ProviderRoutesTab';

vi.mock('next/navigation', () => ({ useRouter: () => ({ refresh: vi.fn() }) }));

vi.mock('@/lib/api/admin', () => ({
  clearOffloadRoute: vi.fn(),
  clearRouteWeight: vi.fn(),
  createProviderRouteModel: vi.fn(),
  createProviderRouteCandidate: vi.fn(),
  deleteProviderRoute: vi.fn(),
  deleteProviderRouteCandidate: vi.fn(),
  getRoutewiseDecisions: vi.fn(() =>
    Promise.resolve({
      model_id: 'minimax-fast',
      range: '24h',
      bucket_seconds: 3600,
      total_requests: 0,
      unattributed_requests: 0,
      lp_status_counts: {},
      selection_share: [],
      hedge_summary: {
        hedged: 0,
        hedge_rate: 0,
        backup_won: 0,
        backup_win_rate: 0,
        median_hedge_delay_ms: null,
      },
      buckets: [],
    }),
  ),
  listOffloadRoutes: vi.fn(),
  listOpenRouterProviderOptions: vi.fn(),
  listProviderKeys: vi.fn(),
  listProviderRoutes: vi.fn(),
  previewRouteEffortPreset: vi.fn(() => Promise.resolve(null)),
  listRecentRequests: vi.fn(() =>
    Promise.resolve({ requests: [], total: 0, limit: 20, offset: 0 }),
  ),
  listRouteWeights: vi.fn(),
  removeProviderRoute: vi.fn(),
  restoreProviderRoute: vi.fn(),
  updateProviderRouteBatch: vi.fn(),
  updateProviderRouteState: vi.fn(),
  listRoutewiseProbeSamples: vi.fn(),
  listRoutewiseSettings: vi.fn(() => Promise.resolve({ model_id: 'minimax-fast', settings: [] })),
  resetRoutewiseSetting: vi.fn(),
  runRoutewiseProbe: vi.fn(),
  setOffloadRoute: vi.fn(),
  setRouteWeight: vi.fn(),
  updateRoutewiseSetting: vi.fn(),
  updateProviderRoute: vi.fn(),
  updateProviderRouteCandidate: vi.fn(),
  updateProviderRouteCapabilities: vi.fn(),
  resetProviderRouteCapabilities: vi.fn(),
  updateProviderRouteStrategy: vi.fn(),
  verifyProviderRoute: vi.fn(),
  verifyProviderRouteModel: vi.fn(),
  verifyProviderRouteCandidate: vi.fn(),
}));

vi.mock('react-hot-toast', () => ({
  default: {
    error: vi.fn(),
    success: vi.fn(),
  },
}));

/** Whether the signed-in administrator has an authenticator: switched per test. */
const twoFactor = vi.hoisted(() => ({ enabled: false }));
vi.mock('@/components/providers/TwoFactorProvider', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/components/providers/TwoFactorProvider')>()),
  useTwoFactor: () => ({
    status: { enabled: twoFactor.enabled },
    isPending: false,
    refresh: vi.fn(),
  }),
}));

import {
  clearRouteWeight,
  createProviderRouteModel,
  createProviderRouteCandidate,
  deleteProviderRoute,
  deleteProviderRouteCandidate,
  listOffloadRoutes,
  listOpenRouterProviderOptions,
  listProviderKeys,
  listProviderRoutes,
  previewRouteEffortPreset,
  listRouteWeights,
  listRoutewiseProbeSamples,
  listRoutewiseSettings,
  removeProviderRoute,
  restoreProviderRoute,
  updateProviderRouteBatch,
  updateProviderRouteState,
  runRoutewiseProbe,
  setOffloadRoute,
  setRouteWeight,
  updateProviderRoute,
  updateProviderRouteCandidate,
  updateProviderRouteCapabilities,
  resetProviderRouteCapabilities,
  updateProviderRouteStrategy,
  verifyProviderRoute,
  verifyProviderRouteModel,
  verifyProviderRouteCandidate,
} from '@/lib/api/admin';
import type { ListProviderApiKeysResponse, ProviderRoute } from '@/lib/api/admin';
import { chooseValue, openOptions } from '@/test-utils/select';
import toast from 'react-hot-toast';
import { APIError } from '@/lib/utils/errors';

// A deployment whose Featherless plan is concurrency-based and whose OpenRouter
// account is used on demand or with a concurrency cap (PROVIDER_ROUTE_TYPES).
const providerOptions = [
  {
    provider: 'featherless',
    label: 'Featherless',
    kind: 'featherless',
    key_provider: 'featherless',
    default_base_url: 'https://api.featherless.ai/v1',
    route_types: ['concurrency' as const],
  },
  {
    provider: 'openrouter',
    label: 'OpenRouter',
    kind: 'openrouter',
    key_provider: 'openrouter',
    default_base_url: 'https://openrouter.ai/api/v1',
    route_types: ['on_demand' as const, 'concurrency' as const],
  },
];

// A GPU server connected without a key, which serves without one.
const labGpuOption = {
  provider: 'lab_gpu',
  label: 'Lab GPU',
  kind: 'openai_compat',
  key_provider: 'lab_gpu',
  default_base_url: 'http://10.0.0.5:8000/v1',
  serves_without_key: true,
};

const openRouterProviderOptions = [
  { provider: 'deepinfra', label: 'DeepInfra' },
  { provider: 'parasail', label: 'Parasail' },
];

const providerKeysResponse = (provider?: string): ListProviderApiKeysResponse => {
  const keys: ListProviderApiKeysResponse['keys'] = [];
  if (provider === 'openrouter') {
    keys.push({
      id: 'key-1',
      provider: 'openrouter',
      key_prefix: 'sk-or...1234',
      label: 'staging',
      source: 'db',
      status: 'active',
      created_at: null,
      min_role: 'free',
    });
  }
  return { provider: provider ?? null, keys };
};

const discoveredOpenRouterProviderOptions = [
  { provider: 'inceptron', label: 'Inceptron' },
  { provider: 'akashml', label: 'AkashML' },
  { provider: 'deepinfra', label: 'DeepInfra' },
  { provider: 'chutes', label: 'Chutes' },
  { provider: 'parasail', label: 'Parasail' },
];

const CNY_ACCOUNTING = { currency: 'CNY' as const };

function fillRuntimeModelPricing() {
  fireEvent.change(screen.getByLabelText('Prompt $/M'), { target: { value: '0.14' } });
  fireEvent.change(screen.getByLabelText('Completion $/M'), { target: { value: '0.28' } });
}

const RUNTIME_MODEL_CAPABILITIES = {
  context_length: 131072,
  max_output_length: 65536,
  input_modalities: ['text', 'image'],
  supports_tools: true,
};

function fillRuntimeModelCapabilities() {
  fireEvent.change(screen.getByLabelText('Context length (tokens)'), {
    target: { value: '131072' },
  });
  fireEvent.change(screen.getByLabelText('Max output (tokens)'), {
    target: { value: '65536' },
  });
  chooseValue(screen.getByLabelText('Image input'), 'yes');
  chooseValue(screen.getByLabelText('Tool calling'), 'yes');
}

// What the fixture route serves with; an added route starts from it.
const ROUTE_CAPABILITIES = {
  context_length: 196608,
  max_output_length: 8192,
  input_modalities: ['text'],
  supports_tools: true,
};

const route = {
  model_id: 'minimax-fast',
  strategy: 'routewise',
  route_id: 'minimax-fast:featherless-api',
  route_type: 'concurrency',
  provider: 'featherless',
  upstream_provider: 'featherless',
  key_provider: 'featherless',
  base_url: 'https://api.featherless.ai/v1',
  deployment_type: 'provider_api' as const,
  api_key_id: null,
  api_key: {
    id: null,
    provider: 'featherless',
    label: 'Provider default',
    key_prefix: null,
    source: 'default' as const,
  },
  provider_model_id: 'MiniMaxAI/MiniMax-M2.5',
  quota_limit: null,
  concurrency_limit: 1,
  endpoint_id: 'minimax-fast:featherless-api',
  yaml_weight: 1,
  effective_weight: 1,
  source: 'yaml' as const,
  updated_at: null,
  updated_by: null,
  capabilities: ROUTE_CAPABILITIES,
  capabilities_baseline: ROUTE_CAPABILITIES,
  capabilities_overridden: false,
  batch_allowed: false,
  batch_allowed_default: false,
  batch_allowed_choice: null,
};

const quotaRoute = {
  ...route,
  route_id: 'minimax-fast:chutes-api',
  route_type: 'quota',
  provider: 'chutes',
  upstream_provider: 'chutes',
  key_provider: 'chutes',
  base_url: 'https://llm.chutes.ai/v1',
  deployment_type: 'provider_api' as const,
  provider_model_id: 'MiniMaxAI/MiniMax-M2.5-TEE',
  quota_limit: 5000,
  concurrency_limit: null,
  quota_current_limit: 5000,
  quota_used: 123,
  quota_remaining: 4877,
  quota_reset_at: '2026-07-04T16:00:00Z',
  endpoint_id: 'minimax-fast:chutes-api',
};

/**
 * Press a button of the confirmation a delete or a reset opens. It is the
 * topmost dialog: a confirmation opens over the dialog that asked for it.
 */
function confirmAction(label: string) {
  const dialogs = screen.getAllByRole('dialog');
  fireEvent.click(within(dialogs[dialogs.length - 1]).getByRole('button', { name: label }));
}

/** Save the open route editor's drafts; the save writes them at once. */
function saveRouteEdit() {
  fireEvent.click(screen.getByRole('button', { name: /^Save changes to .+ \/ .+$/ }));
}

describe('ProviderRoutesTab', () => {
  afterEach(() => {
    cleanup();
  });

  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(listRouteWeights).mockResolvedValue([
      {
        model_id: route.model_id,
        strategy: route.strategy,
        endpoint_id: route.endpoint_id,
        provider: route.provider,
        base_url: route.base_url,
        yaml_weight: route.yaml_weight,
        override_weight: null,
        effective_weight: route.effective_weight,
      },
    ]);
    vi.mocked(listOpenRouterProviderOptions).mockResolvedValue({
      provider_model_id: 'minimax/minimax-m2.5',
      providers: discoveredOpenRouterProviderOptions,
    });
    vi.mocked(listRoutewiseProbeSamples).mockResolvedValue({ samples: [] });
    vi.mocked(runRoutewiseProbe).mockResolvedValue({ results: [] });
    vi.mocked(verifyProviderRoute).mockResolvedValue({ ok: true });
    vi.mocked(verifyProviderRouteCandidate).mockResolvedValue({ ok: true });
    vi.mocked(verifyProviderRouteModel).mockResolvedValue({ ok: true });
    vi.mocked(listOffloadRoutes).mockResolvedValue({
      queue_enabled: true,
      max_wait_seconds: 30,
      offload_routes: [],
    });
  });

  it('marks the offload route of a fixed model and saves a new one', async () => {
    const fixedRoute = { ...route, strategy: 'fixed', route_type: 'on_demand' };
    const reservedRoute = {
      ...fixedRoute,
      route_id: 'minimax-fast:openrouter-api',
      provider: 'openrouter',
      upstream_provider: 'openrouter',
      key_provider: 'openrouter',
      base_url: 'https://openrouter.ai/api/v1',
      deployment_type: 'provider_api' as const,
      endpoint_id: 'minimax-fast:openrouter-api',
    };
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [fixedRoute, reservedRoute],
    });
    const offload = {
      model_id: 'minimax-fast',
      route_id: reservedRoute.route_id,
      wait_seconds: 5,
      endpoint_id: reservedRoute.endpoint_id,
      active: true,
      inactive_reason: null,
      updated_at: null,
      updated_by: 'admin@example.com',
      engine_queue_limit: null,
      max_input_tokens: null,
    };
    vi.mocked(listOffloadRoutes).mockResolvedValue({
      queue_enabled: true,
      max_wait_seconds: 30,
      offload_routes: [offload],
    });
    vi.mocked(setOffloadRoute).mockResolvedValue({
      model_id: 'minimax-fast',
      offload: { ...offload, route_id: fixedRoute.route_id, endpoint_id: fixedRoute.endpoint_id },
    });

    render(<ProviderRoutesTab />);

    expect(await screen.findByTestId('offload-route-panel')).toBeInTheDocument();
    expect(await screen.findByTestId(`offload-badge-${reservedRoute.route_id}`)).toHaveTextContent(
      'Offload',
    );
    expect(screen.queryByTestId(`offload-badge-${fixedRoute.route_id}`)).not.toBeInTheDocument();

    chooseValue(screen.getByLabelText('Offload route'), fixedRoute.route_id);
    expect(setOffloadRoute).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Save changes to Queue offload' }));
    expect(screen.queryByRole('dialog')).toBeNull();

    await waitFor(() => {
      expect(setOffloadRoute).toHaveBeenCalledWith('minimax-fast', fixedRoute.route_id, 5, {
        engineQueueLimit: null,
        maxInputTokens: null,
      });
    });
    // The badge follows the saved route without a reload.
    expect(await screen.findByTestId(`offload-badge-${fixedRoute.route_id}`)).toBeInTheDocument();
    expect(screen.queryByTestId(`offload-badge-${reservedRoute.route_id}`)).not.toBeInTheDocument();
  });

  it('shows no offload panel for a routewise model without one', async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route],
    });
    vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'featherless', keys: [] });

    render(<ProviderRoutesTab />);

    expect(await screen.findByText('minimax-fast')).toBeInTheDocument();
    expect(screen.queryByTestId('offload-route-panel')).not.toBeInTheDocument();
  });

  it('shows no offload panel for a fixed model with no second route', async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [{ ...route, strategy: 'fixed', route_type: 'on_demand' }],
    });

    render(<ProviderRoutesTab />);

    expect(
      await screen.findByLabelText('Runtime weight for minimax-fast:featherless-api'),
    ).toBeInTheDocument();
    await waitFor(() => expect(listOffloadRoutes).toHaveBeenCalled());
    expect(screen.queryByTestId('offload-route-panel')).not.toBeInTheDocument();
  });

  describe('a router the model catalog sets (nimbus)', () => {
    const localRoute: ProviderRoute = {
      ...route,
      strategy: 'nimbus',
      admission: 'nimbus',
      self_hosted: true,
      route_id: 'engine',
      endpoint_id: 'engine',
      route_type: 'on_demand',
      concurrency_limit: null,
      provider: 'local',
      upstream_provider: 'local',
      key_provider: 'local',
      base_url: 'http://localhost/v1',
    };
    const cloudRoute = {
      ...localRoute,
      admission: null,
      self_hosted: false,
      route_id: 'minimax-fast:openrouter-api',
      provider: 'openrouter',
      upstream_provider: 'openrouter',
      key_provider: 'openrouter',
      base_url: 'https://openrouter.ai/api/v1',
      endpoint_id: 'minimax-fast:openrouter-api',
    };

    const showRoutes = (routes: ProviderRoute[]) => {
      vi.mocked(listProviderRoutes).mockResolvedValue({
        provider_options: providerOptions,
        openrouter_provider_options: openRouterProviderOptions,
        routes,
      });
      render(<ProviderRoutesTab />);
    };

    const cardHeaders = (card: HTMLElement) =>
      Array.from(
        within(card).getByText('Actions').parentElement!.children,
        (cell) => cell.textContent,
      );

    it('renders Local (Nimbus) and Remote (RouteWise) cards with collapsible RouteWise decisions', async () => {
      showRoutes([localRoute, cloudRoute]);

      const policy = await screen.findByLabelText('Routing policy');
      expect(policy).toHaveTextContent(/^Nimbus$/);
      expect(policy).not.toHaveTextContent('(catalog)');
      expect(policy).toBeEnabled();
      expect(screen.queryByLabelText('Cloud policy')).not.toBeInTheDocument();
      expect(screen.queryByTestId('route-weights-note')).not.toBeInTheDocument();

      const localCard = screen.getByTestId('nimbus-local-card');
      expect(within(localCard).getByRole('heading', { name: 'Local' })).toBeVisible();
      expect(within(localCard).getByText('Nimbus')).toBeVisible();
      expect(cardHeaders(localCard)).toEqual(['Target', 'API key', 'Status', 'Actions']);
      expect(within(localCard).getByText(localRoute.endpoint_id)).toBeInTheDocument();
      expect(within(localCard).queryByText('Deployment')).not.toBeInTheDocument();
      expect(within(localCard).queryByLabelText(/weight/i)).not.toBeInTheDocument();

      const remoteCard = screen.getByTestId('nimbus-remote-card');
      expect(within(remoteCard).getByRole('heading', { name: 'Remote' })).toBeVisible();
      expect(within(remoteCard).getByText('RouteWise')).toBeVisible();
      expect(screen.getAllByRole('button', { name: 'Add provider' })).toHaveLength(1);
      expect(within(remoteCard).getByRole('button', { name: 'Add provider' })).toBeVisible();
      expect(cardHeaders(remoteCard)).toEqual([
        'Candidate',
        'Target',
        'API key',
        'Limit',
        'Status',
        'Actions',
      ]);
      const cloudRow = within(
        within(remoteCard).getByText(cloudRoute.endpoint_id).closest<HTMLElement>('.grid')!,
      );
      expect(cloudRow.getByText('Limit').parentElement).toHaveTextContent('Unlimited');
      expect(screen.queryByLabelText(/weight/i)).not.toBeInTheDocument();
      expect(screen.queryByText('1 / 1')).not.toBeInTheDocument();

      // RouteWise decisions stays collapsed inside Remote by default; parameters live on Settings.
      const decisionsToggle = within(remoteCard).getByRole('button', {
        name: /RouteWise decisions/i,
      });
      expect(decisionsToggle).toHaveAttribute('aria-expanded', 'false');
      expect(screen.queryByRole('region', { name: 'RouteWise decisions' })).not.toBeInTheDocument();
      expect(
        within(remoteCard).queryByRole('button', { name: /RouteWise parameters/i }),
      ).not.toBeInTheDocument();
      expect(screen.queryByLabelText('Cost budget alpha value')).not.toBeInTheDocument();
      expect(listRoutewiseSettings).not.toHaveBeenCalled();

      fireEvent.click(decisionsToggle);
      expect(decisionsToggle).toHaveAttribute('aria-expanded', 'true');
      expect(
        await within(remoteCard).findByRole('region', { name: 'RouteWise decisions' }),
      ).toBeVisible();

      await waitFor(() => expect(listOffloadRoutes).toHaveBeenCalled());
      expect(screen.queryByTestId('offload-route-panel')).not.toBeInTheDocument();
    });

    it('allows switching a catalog Nimbus model live to routewise and back to nimbus', async () => {
      showRoutes([
        { ...localRoute, configured_strategy: 'nimbus' },
        { ...cloudRoute, configured_strategy: 'nimbus' },
      ]);
      vi.mocked(updateProviderRouteStrategy)
        .mockResolvedValueOnce({
          model_id: 'minimax-fast',
          strategy: 'routewise',
          configured_strategy: 'nimbus',
          provider_options: providerOptions,
          openrouter_provider_options: openRouterProviderOptions,
          routes: [
            { ...localRoute, strategy: 'routewise', configured_strategy: 'nimbus' },
            { ...cloudRoute, strategy: 'routewise', configured_strategy: 'nimbus' },
          ],
        })
        .mockResolvedValueOnce({
          model_id: 'minimax-fast',
          strategy: 'nimbus',
          configured_strategy: 'nimbus',
          provider_options: providerOptions,
          openrouter_provider_options: openRouterProviderOptions,
          routes: [
            { ...localRoute, strategy: 'nimbus', configured_strategy: 'nimbus' },
            { ...cloudRoute, strategy: 'nimbus', configured_strategy: 'nimbus' },
          ],
        });

      const policy = await screen.findByLabelText('Routing policy');
      chooseValue(policy, 'routewise');
      fireEvent.click(
        screen.getByRole('button', { name: 'Save changes to minimax-fast routing policy' }),
      );
      await waitFor(() =>
        expect(updateProviderRouteStrategy).toHaveBeenCalledWith('minimax-fast', 'routewise'),
      );

      const switchedPolicy = await screen.findByLabelText('Routing policy');
      expect(switchedPolicy).toHaveTextContent('RouteWise');
      chooseValue(switchedPolicy, 'nimbus');
      fireEvent.click(
        screen.getByRole('button', { name: 'Save changes to minimax-fast routing policy' }),
      );
      await waitFor(() =>
        expect(updateProviderRouteStrategy).toHaveBeenCalledWith('minimax-fast', 'nimbus'),
      );
      expect(await screen.findByTestId('nimbus-local-card')).toBeInTheDocument();
      expect(screen.getByLabelText('Routing policy')).toHaveTextContent(/^Nimbus$/);
    });

    it('allows switching a catalog Nimbus model live to fixed and back to nimbus', async () => {
      showRoutes([
        { ...localRoute, configured_strategy: 'nimbus' },
        { ...cloudRoute, configured_strategy: 'nimbus' },
      ]);
      vi.mocked(updateProviderRouteStrategy)
        .mockResolvedValueOnce({
          model_id: 'minimax-fast',
          strategy: 'fixed',
          configured_strategy: 'nimbus',
          provider_options: providerOptions,
          openrouter_provider_options: openRouterProviderOptions,
          routes: [
            { ...localRoute, strategy: 'fixed', configured_strategy: 'nimbus' },
            { ...cloudRoute, strategy: 'fixed', configured_strategy: 'nimbus' },
          ],
        })
        .mockResolvedValueOnce({
          model_id: 'minimax-fast',
          strategy: 'nimbus',
          configured_strategy: 'nimbus',
          provider_options: providerOptions,
          openrouter_provider_options: openRouterProviderOptions,
          routes: [
            { ...localRoute, strategy: 'nimbus', configured_strategy: 'nimbus' },
            { ...cloudRoute, strategy: 'nimbus', configured_strategy: 'nimbus' },
          ],
        });

      const policy = await screen.findByLabelText('Routing policy');
      expect(policy).toHaveTextContent(/^Nimbus$/);
      chooseValue(policy, 'fixed');
      fireEvent.click(
        screen.getByRole('button', { name: 'Save changes to minimax-fast routing policy' }),
      );
      await waitFor(() =>
        expect(updateProviderRouteStrategy).toHaveBeenCalledWith('minimax-fast', 'fixed'),
      );

      const switchedPolicy = await screen.findByLabelText('Routing policy');
      expect(switchedPolicy).toHaveTextContent(/^Fixed$/);
      chooseValue(switchedPolicy, 'nimbus');
      fireEvent.click(
        screen.getByRole('button', { name: 'Save changes to minimax-fast routing policy' }),
      );
      await waitFor(() =>
        expect(updateProviderRouteStrategy).toHaveBeenCalledWith('minimax-fast', 'nimbus'),
      );
      expect(await screen.findByTestId('nimbus-local-card')).toBeInTheDocument();
    });

    it('shows Weight editing only on Local when a Nimbus model has multiple local engines', async () => {
      const localTwo: ProviderRoute = {
        ...localRoute,
        route_id: 'engine-2',
        endpoint_id: 'engine-2',
        base_url: 'http://localhost:12004/v1',
      };
      vi.mocked(setRouteWeight).mockResolvedValue({
        model_id: 'minimax-fast',
        endpoint_id: 'engine',
        strategy: 'nimbus',
        provider: 'local',
        base_url: 'http://localhost/v1',
        yaml_weight: 1,
        override_weight: 2,
        effective_weight: 2,
      });
      showRoutes([localRoute, localTwo, cloudRoute]);

      const localCard = await screen.findByTestId('nimbus-local-card');
      const remoteCard = screen.getByTestId('nimbus-remote-card');
      expect(cardHeaders(localCard)).toEqual(['Target', 'API key', 'Weight', 'Status', 'Actions']);
      expect(cardHeaders(remoteCard)).toEqual([
        'Candidate',
        'Target',
        'API key',
        'Limit',
        'Status',
        'Actions',
      ]);
      expect(within(remoteCard).queryByLabelText(/weight/i)).not.toBeInTheDocument();

      const weightInput = within(localCard).getByLabelText('Runtime weight for engine');
      expect(weightInput).toHaveValue(1);
      fireEvent.change(weightInput, { target: { value: '2' } });
      expect(screen.getByLabelText('Selected model')).toBeDisabled();
      fireEvent.click(screen.getByRole('button', { name: 'Save changes to minimax-fast weights' }));
      await waitFor(() => expect(setRouteWeight).toHaveBeenCalledWith('minimax-fast', 'engine', 2));
      await waitFor(() => expect(screen.getByLabelText('Selected model')).toBeEnabled());
    });

    it('shows cloud quota, saves a cloud concurrency limit, and clears stale drafts on modal edit', async () => {
      const concurrency = {
        ...cloudRoute,
        route_id: 'concurrency-api',
        endpoint_id: 'concurrency-api',
        openrouter_provider: 'deepinfra',
        route_type: 'concurrency',
        concurrency_limit: 4,
        source: 'runtime' as const,
      };
      const removed = {
        ...concurrency,
        route_id: 'removed',
        endpoint_id: 'removed',
        removed: true,
      };
      showRoutes([
        localRoute,
        cloudRoute,
        concurrency,
        { ...quotaRoute, strategy: 'nimbus' },
        removed,
      ]);
      vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'openrouter', keys: [] });
      vi.mocked(updateProviderRouteCandidate)
        .mockResolvedValueOnce({
          ...concurrency,
          concurrency_limit: 6,
        })
        .mockResolvedValueOnce({
          ...concurrency,
          concurrency_limit: 9,
        });

      const remoteCard = await screen.findByTestId('nimbus-remote-card');
      const quotaRow = within(
        within(remoteCard).getByText(quotaRoute.endpoint_id).closest<HTMLElement>('.grid')!,
      );
      expect(quotaRow.getByText('4,877 left')).toBeInTheDocument();
      expect(quotaRow.getByText('of 5,000 today')).toBeInTheDocument();

      fireEvent.click(within(remoteCard).getByRole('button', { name: /RouteWise decisions/i }));
      expect(await within(remoteCard).findByTestId('routewise-quota-summary')).toHaveTextContent(
        '4,877 left / 5,000',
      );

      const removedRow = within(
        within(remoteCard).getByText(removed.endpoint_id).closest<HTMLElement>('.grid')!,
      );
      expect(removedRow.getByText('Limit').parentElement).toHaveTextContent('—');
      expect(removedRow.queryByRole('spinbutton')).not.toBeInTheDocument();
      const limit = within(remoteCard).getByLabelText(
        `Concurrency limit for ${concurrency.endpoint_id}`,
      );
      expect(limit).toHaveValue(4);
      fireEvent.change(limit, { target: { value: '6' } });
      expect(screen.getByLabelText('Selected model')).toBeDisabled();
      fireEvent.click(
        screen.getByRole('button', {
          name: `Save changes to ${concurrency.endpoint_id} concurrency limit`,
        }),
      );
      await waitFor(() => expect(screen.getByLabelText('Selected model')).toBeEnabled());
      expect(updateProviderRouteCandidate).toHaveBeenCalledWith(
        concurrency.model_id,
        concurrency.route_id,
        { concurrency_limit: 6 },
      );
      expect(limit).toHaveValue(6);
      expect(setRouteWeight).not.toHaveBeenCalled();

      // An inline concurrency draft is cleared after saving the same route in the Edit modal.
      fireEvent.change(limit, { target: { value: '7' } });
      const concurrencyRow = within(limit.closest<HTMLElement>('.grid')!);
      fireEvent.click(concurrencyRow.getByRole('button', { name: 'Edit' }));
      const dialog = within(await screen.findByRole('dialog'));
      fireEvent.change(dialog.getByLabelText('Local concurrency limit'), {
        target: { value: '9' },
      });
      fireEvent.click(dialog.getByRole('button', { name: /^Save changes/ }));
      await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
      expect(limit).toHaveValue(9);
      expect(screen.getByLabelText('Selected model')).toBeEnabled();
    });

    it('describes inactive Nimbus routes and restoring their saved settings', async () => {
      const removed = { ...cloudRoute, route_id: 'removed', endpoint_id: 'removed', removed: true };
      showRoutes([localRoute, { ...cloudRoute, disabled: true }, removed]);
      expect(await screen.findByText('Disabled')).toHaveAttribute(
        'title',
        'This route is excluded from routing.',
      );
      expect(screen.getByText('Deleted')).toHaveAttribute(
        'title',
        'This route stays deleted after restarts. Restore returns it with its saved settings and enabled state.',
      );
      expect(screen.queryByTitle(/weight/i)).not.toBeInTheDocument();

      const row = within(screen.getByText(localRoute.endpoint_id).closest<HTMLElement>('.grid')!);
      fireEvent.click(row.getByRole('button', { name: 'Delete' }));
      const dialog = screen.getByRole('dialog');
      expect(dialog).toHaveTextContent('saved settings');
      expect(dialog).not.toHaveTextContent(/weight/i);
    });

    it('offers cloud resource types, defaults to provider_api, and hides deployment and weight when adding a provider', async () => {
      vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'chutes', keys: [] });
      vi.mocked(createProviderRouteCandidate).mockResolvedValue({
        ...cloudRoute,
        route_id: 'minimax-fast:chutes-api',
        endpoint_id: 'minimax-fast:chutes-api',
        provider: 'chutes',
        upstream_provider: 'chutes',
        key_provider: 'chutes',
        base_url: 'https://llm.chutes.ai/v1',
        deployment_type: 'provider_api',
        source: 'runtime',
      });
      showRoutes([localRoute, cloudRoute]);
      const remoteCard = await screen.findByTestId('nimbus-remote-card');
      fireEvent.click(within(remoteCard).getByRole('button', { name: 'Add provider' }));
      const dialog = within(screen.getByRole('dialog'));
      expect(dialog.queryByLabelText(/weight/i)).not.toBeInTheDocument();
      expect(dialog.queryByLabelText('Deployment type')).not.toBeInTheDocument();
      const options = within(openOptions(dialog.getByLabelText('Route type')));
      for (const name of ['On-demand', 'Quota', 'Concurrency']) {
        expect(options.getByRole('option', { name })).toBeInTheDocument();
      }
      fireEvent.keyDown(dialog.getByLabelText('Route type'), { key: 'Escape' });

      fireEvent.change(dialog.getByLabelText('Provider model ID'), {
        target: { value: 'MiniMaxAI/MiniMax-M2.5' },
      });
      fireEvent.click(dialog.getByRole('button', { name: 'Add' }));
      await waitFor(() =>
        expect(createProviderRouteCandidate).toHaveBeenCalledWith(
          'minimax-fast',
          expect.objectContaining({ deployment_type: 'provider_api' }),
        ),
      );
    });
  });

  it('still shows a stored offload policy on a fixed model left with one route', async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [{ ...route, strategy: 'fixed', route_type: 'on_demand' }],
    });
    vi.mocked(listOffloadRoutes).mockResolvedValue({
      queue_enabled: true,
      max_wait_seconds: 30,
      offload_routes: [
        {
          model_id: 'minimax-fast',
          route_id: 'minimax-fast:openrouter-api',
          wait_seconds: 5,
          endpoint_id: 'minimax-fast:openrouter-api',
          active: false,
          inactive_reason: 'The offload route is no longer one of the model’s routes.',
          updated_at: null,
          updated_by: 'admin@example.com',
          engine_queue_limit: null,
          max_input_tokens: null,
        },
      ],
    });

    render(<ProviderRoutesTab />);

    expect(await screen.findByTestId('offload-route-panel')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Clear offload route' })).toBeEnabled();
  });

  it('keeps the routes table when the offload routes fail to load', async () => {
    const fixedRoute = { ...route, strategy: 'fixed' };
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [fixedRoute],
    });
    vi.mocked(listOffloadRoutes).mockRejectedValue(new Error('offload store down'));

    render(<ProviderRoutesTab />);

    expect(
      await screen.findByText('Failed to load offload routes: offload store down'),
    ).toBeInTheDocument();
    expect(
      screen.getByLabelText('Runtime weight for minimax-fast:featherless-api'),
    ).toBeInTheDocument();
  });

  it('renders routewise provider candidates without weight columns', async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route],
    });
    vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'featherless', keys: [] });

    render(<ProviderRoutesTab />);

    expect(await screen.findByText('minimax-fast')).toBeInTheDocument();
    expect(screen.getByText('Featherless')).toBeInTheDocument();
    expect(screen.getByText('Configured default featherless key')).toBeInTheDocument();
    expect(screen.queryByText('Effective')).not.toBeInTheDocument();
  });

  it('says No key for a route that sends none, and offers no default key for its provider', async () => {
    // A GPU server connected without a key: its routes send none.
    const keylessRoute = {
      ...route,
      model_id: 'qwen3-8b',
      strategy: 'fixed',
      route_id: 'qwen3-8b:lab_gpu-api',
      route_type: 'on_demand',
      provider: 'lab_gpu',
      upstream_provider: 'lab_gpu',
      key_provider: 'lab_gpu',
      base_url: 'http://10.0.0.5:8000/v1',
      deployment_type: 'self_hosted' as const,
      api_key: {
        id: null,
        provider: 'lab_gpu',
        label: 'No key',
        key_prefix: null,
        source: 'none' as const,
      },
      provider_model_id: 'Qwen/Qwen3-8B',
      concurrency_limit: null,
      endpoint_id: 'qwen3-8b:lab_gpu-api',
    };
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: [...providerOptions, labGpuOption],
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route, keylessRoute],
    });
    vi.mocked(listProviderKeys).mockImplementation(async (provider?: string) =>
      providerKeysResponse(provider),
    );

    render(<ProviderRoutesTab />);

    // Another model's new route to the same server sends none either.
    fireEvent.click(await screen.findByRole('button', { name: 'Add provider' }));
    const create = screen.getByRole('dialog', { name: 'Add provider route' });
    chooseValue(within(create).getByLabelText('Provider'), 'lab_gpu');
    await waitFor(() => expect(listProviderKeys).toHaveBeenCalledWith('lab_gpu'));
    expect(within(create).getByLabelText('API key')).toHaveTextContent('No key');
    chooseValue(within(create).getByLabelText('Provider'), 'openrouter');
    expect(within(create).getByLabelText('API key')).toHaveTextContent(
      'Configured default openrouter key',
    );
    fireEvent.click(within(create).getByRole('button', { name: 'Cancel' }));

    chooseValue(screen.getByLabelText('Selected model'), 'qwen3-8b');
    expect(await screen.findByText('No key')).toBeInTheDocument();
    expect(screen.queryByText('Configured default lab_gpu key')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
    const key = within(screen.getByRole('dialog')).getByLabelText('API key');
    expect(key).toHaveAttribute('data-value', '');
    expect(key).toHaveTextContent('No key');
  });

  it('offers no default key for a provider connected without one before its first route', async () => {
    // Where Connect GPU server sends the administrator for a model it did not save.
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: [...providerOptions, labGpuOption],
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route],
    });
    vi.mocked(listProviderKeys).mockImplementation(async (provider?: string) =>
      providerKeysResponse(provider),
    );

    render(<ProviderRoutesTab />);

    fireEvent.click(await screen.findByRole('button', { name: 'Add provider' }));
    const create = screen.getByRole('dialog', { name: 'Add provider route' });
    chooseValue(within(create).getByLabelText('Provider'), 'lab_gpu');
    await waitFor(() => expect(listProviderKeys).toHaveBeenCalledWith('lab_gpu'));
    const key = within(create).getByLabelText('API key');
    expect(key).toHaveAttribute('data-value', '');
    expect(key).toHaveTextContent('No key');
    expect(screen.queryByText('Configured default lab_gpu key')).toBeNull();
  });

  it('shows current daily quota remaining in the RouteWise summary and routes table', async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [quotaRoute, route],
    });
    vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'chutes', keys: [] });

    render(<ProviderRoutesTab />);

    expect(await screen.findByTestId('routewise-quota-summary')).toHaveTextContent(
      '4,877 left / 5,000',
    );
    expect(screen.getByText('4,877 left')).toBeInTheDocument();
    expect(screen.getByText('of 5,000 today')).toBeInTheDocument();
  });

  it('hides fixed weight when adding a routewise provider route', async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route],
    });
    vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'openrouter', keys: [] });

    render(<ProviderRoutesTab />);

    fireEvent.click(await screen.findByRole('button', { name: 'Add provider' }));

    expect(screen.getByLabelText('Routing policy')).toHaveTextContent('RouteWise');
    expect(screen.queryByLabelText('Fixed weight')).not.toBeInTheDocument();
  });

  it('holds the model selection while an offload draft is unsaved, after a failed save too', async () => {
    const fixedRoute = { ...route, strategy: 'fixed', route_type: 'on_demand' };
    // Offload needs a second route to point at, on each model.
    const secondRoute = (base: typeof fixedRoute) => ({
      ...base,
      route_id: `${base.model_id}:openrouter-api`,
      provider: 'openrouter',
      upstream_provider: 'openrouter',
      key_provider: 'openrouter',
      base_url: 'https://openrouter.ai/api/v1',
      endpoint_id: `${base.model_id}:openrouter-api`,
    });
    const otherRoute = {
      ...fixedRoute,
      model_id: 'other-model',
      route_id: 'other-model:chutes-api',
      endpoint_id: 'other-model:chutes-api',
    };
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [fixedRoute, secondRoute(fixedRoute), otherRoute, secondRoute(otherRoute)],
    });
    vi.mocked(setOffloadRoute).mockRejectedValueOnce(new Error('offload store down'));

    render(<ProviderRoutesTab />);
    await screen.findByTestId('offload-route-panel');
    const selector = screen.getByLabelText('Selected model');
    const createModel = screen.getByRole('button', { name: 'Create model' });
    expect(selector).toBeEnabled();

    // The prefilled wait typed again is no change, and holds nothing.
    fireEvent.change(screen.getByLabelText('Offload wait seconds'), { target: { value: '5' } });
    expect(selector).toBeEnabled();
    chooseValue(screen.getByLabelText('Offload route'), fixedRoute.route_id);
    expect(selector).toBeDisabled();
    expect(createModel).toBeDisabled();
    fireEvent.change(screen.getByLabelText('Offload wait seconds'), { target: { value: '9' } });

    // A failed save keeps the drafts, and the hold with them.
    fireEvent.click(screen.getByRole('button', { name: 'Save changes to Queue offload' }));
    expect(await screen.findByText(/offload store down/)).toBeInTheDocument();
    expect(selector).toBeDisabled();
    expect(screen.getByLabelText('Offload wait seconds')).toHaveValue(9);

    // Discard releases it; the next model starts from its own stored values.
    fireEvent.click(screen.getByRole('button', { name: 'Discard changes to Queue offload' }));
    expect(selector).toBeEnabled();
    expect(createModel).toBeEnabled();
    chooseValue(selector, 'other-model');
    expect(selector).toHaveAttribute('data-value', 'other-model');
    expect(await screen.findByLabelText('Offload wait seconds')).toHaveValue(5);
    expect(screen.getByLabelText('Offload route')).toHaveAttribute('data-value', '');
    expect(setOffloadRoute).toHaveBeenCalledTimes(1);
  });

  it('holds the model selection while an offload save runs, and releases it once saved', async () => {
    const fixedRoute = { ...route, strategy: 'fixed', route_type: 'on_demand' };
    const reservedRoute = {
      ...fixedRoute,
      route_id: 'minimax-fast:openrouter-api',
      provider: 'openrouter',
      upstream_provider: 'openrouter',
      key_provider: 'openrouter',
      base_url: 'https://openrouter.ai/api/v1',
      endpoint_id: 'minimax-fast:openrouter-api',
    };
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [fixedRoute, reservedRoute],
    });
    let finish!: (value: Awaited<ReturnType<typeof setOffloadRoute>>) => void;
    vi.mocked(setOffloadRoute).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );

    render(<ProviderRoutesTab />);
    await screen.findByTestId('offload-route-panel');
    const selector = screen.getByLabelText('Selected model');
    chooseValue(screen.getByLabelText('Offload route'), fixedRoute.route_id);
    fireEvent.click(screen.getByRole('button', { name: 'Save changes to Queue offload' }));
    await waitFor(() => expect(setOffloadRoute).toHaveBeenCalledTimes(1));
    expect(selector).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Create model' })).toBeDisabled();

    finish({
      model_id: 'minimax-fast',
      offload: {
        model_id: 'minimax-fast',
        route_id: fixedRoute.route_id,
        wait_seconds: 5,
        endpoint_id: fixedRoute.endpoint_id,
        active: true,
        inactive_reason: null,
        updated_at: null,
        updated_by: 'admin@example.com',
        engine_queue_limit: null,
        max_input_tokens: null,
      },
    });
    await waitFor(() => expect(selector).toBeEnabled());
    expect(setOffloadRoute).toHaveBeenCalledTimes(1);
  });

  it('does not show RouteWise parameters: they are on Settings → Providers & Routing', async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route],
    });

    render(<ProviderRoutesTab />);

    expect(await screen.findByLabelText('Selected model')).toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: 'RouteWise parameters' })).not.toBeInTheDocument();
    expect(screen.queryByLabelText('Cost budget alpha value')).not.toBeInTheDocument();
    expect(listRoutewiseSettings).not.toHaveBeenCalled();
  });

  describe('opened on the model a link names', () => {
    // Listed first: the tab opens on it when no link names another.
    const firstRoute = {
      ...route,
      model_id: 'alpha-model',
      route_id: 'alpha-model:featherless-api',
      endpoint_id: 'alpha-model:featherless-api',
    };

    beforeEach(() => {
      vi.mocked(listProviderRoutes).mockResolvedValue({
        provider_options: providerOptions,
        openrouter_provider_options: openRouterProviderOptions,
        routes: [route, firstRoute],
      });
    });

    it('opens on that model rather than the first', async () => {
      render(<ProviderRoutesTab initialModel="minimax-fast" />);

      const selector = await screen.findByLabelText('Selected model');
      await waitFor(() => expect(selector).toHaveAttribute('data-value', 'minimax-fast'));
      expect(screen.queryByText(/^No routes are listed for/)).not.toBeInTheDocument();
    });

    it('says when the gateway lists no such model, until another is chosen', async () => {
      render(<ProviderRoutesTab initialModel="new-model" />);

      expect(
        await screen.findByText(
          'No routes are listed for new-model. A model added to the model catalog is listed here once the gateway has restarted.',
        ),
      ).toBeInTheDocument();
      const selector = screen.getByLabelText('Selected model');
      expect(selector).toHaveAttribute('data-value', 'alpha-model');
      chooseValue(selector, 'minimax-fast');
      expect(selector).toHaveAttribute('data-value', 'minimax-fast');
      expect(screen.queryByText(/^No routes are listed for/)).not.toBeInTheDocument();
    });
  });

  describe('routing policy and the panels it shows', () => {
    const HELD = 'Save or discard the unsaved changes first';
    const BLOCKED = 'Save or discard the other unsaved changes first';
    it('holds the routing policy while a Queue offload draft is unsaved', async () => {
      const fixedRoute = { ...route, strategy: 'fixed', route_type: 'on_demand' };
      vi.mocked(listProviderRoutes).mockResolvedValue({
        provider_options: providerOptions,
        openrouter_provider_options: openRouterProviderOptions,
        routes: [
          fixedRoute,
          {
            ...fixedRoute,
            route_id: 'minimax-fast:openrouter-api',
            provider: 'openrouter',
            upstream_provider: 'openrouter',
            key_provider: 'openrouter',
            base_url: 'https://openrouter.ai/api/v1',
            endpoint_id: 'minimax-fast:openrouter-api',
          },
        ],
      });

      render(<ProviderRoutesTab />);
      await screen.findByTestId('offload-route-panel');
      const policy = screen.getByLabelText('Routing policy');
      expect(policy).toBeEnabled();

      // Switching to routewise would unmount the offload panel and drop a new draft.
      chooseValue(screen.getByLabelText('Offload route'), 'minimax-fast:openrouter-api');
      expect(policy).toBeDisabled();
      expect(policy).toHaveAttribute('title', HELD);

      fireEvent.click(screen.getByRole('button', { name: 'Discard changes to Queue offload' }));
      expect(policy).toBeEnabled();
    });

    it('holds the routing policy while a fixed weight is unsaved, and the other way round', async () => {
      const fixedRoute = { ...route, strategy: 'fixed' };
      vi.mocked(listProviderRoutes).mockResolvedValue({
        provider_options: providerOptions,
        openrouter_provider_options: openRouterProviderOptions,
        routes: [fixedRoute],
      });
      render(<ProviderRoutesTab />);
      const weight = await screen.findByLabelText(`Runtime weight for ${fixedRoute.endpoint_id}`);
      const policy = screen.getByLabelText('Routing policy');
      const discardWeights = () =>
        fireEvent.click(
          screen.getByRole('button', { name: 'Discard changes to minimax-fast weights' }),
        );

      // Switching to routewise would hide the weights, and the draft with them.
      fireEvent.change(weight, { target: { value: '3' } });
      expect(policy).toBeDisabled();
      expect(policy).toHaveAttribute('title', HELD);
      discardWeights();
      expect(policy).toBeEnabled();

      // A weight changed after the policy holds the policy's Save instead.
      chooseValue(policy, 'routewise');
      const savePolicy = screen.getByRole('button', {
        name: 'Save changes to minimax-fast routing policy',
      });
      expect(savePolicy).toBeEnabled();
      fireEvent.change(weight, { target: { value: '3' } });
      expect(savePolicy).toBeDisabled();
      expect(screen.getByText(BLOCKED)).toBeVisible();
      discardWeights();
      expect(savePolicy).toBeEnabled();

      expect(updateProviderRouteStrategy).not.toHaveBeenCalled();
      expect(setRouteWeight).not.toHaveBeenCalled();
    });
  });

  it('shows fixed weight when adding a fixed provider route', async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [{ ...route, strategy: 'fixed' }],
    });
    vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'openrouter', keys: [] });

    render(<ProviderRoutesTab />);

    fireEvent.click(await screen.findByRole('button', { name: 'Add provider' }));

    expect(screen.getByLabelText('Routing policy')).toHaveTextContent('Fixed');
    // Fixed routing takes on_demand routes alone, so there is no choice to offer.
    const routeType = screen.getByLabelText('Route type');
    expect(routeType.tagName).toBe('OUTPUT');
    expect(routeType).toHaveTextContent('On-demand');
    expect(routeType).toHaveAccessibleDescription(
      'Quota and concurrency routes require the routewise routing policy.',
    );
    expect(screen.queryByRole('combobox', { name: 'Route type' })).not.toBeInTheDocument();
    expect(screen.getByLabelText('Fixed weight')).toHaveValue(1);
  });

  it('holds the weights bar while another route write runs, then saves the drafts', async () => {
    const fixedRoute = { ...route, strategy: 'fixed' };
    const otherRoute = {
      ...fixedRoute,
      route_id: 'minimax-fast:chutes-api',
      provider: 'chutes',
      upstream_provider: 'chutes',
      key_provider: 'chutes',
      endpoint_id: 'minimax-fast:chutes-api',
    };
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [fixedRoute, otherRoute],
    });
    const weightOf = (endpointId: string, override: number | null) => ({
      model_id: 'minimax-fast',
      strategy: 'fixed',
      endpoint_id: endpointId,
      provider: 'featherless',
      base_url: 'https://api.featherless.ai/v1',
      yaml_weight: 1,
      override_weight: override,
      effective_weight: override ?? 1,
    });
    vi.mocked(listRouteWeights).mockResolvedValue([
      weightOf('minimax-fast:featherless-api', null),
      weightOf('minimax-fast:chutes-api', null),
    ]);
    vi.mocked(setRouteWeight).mockResolvedValue(weightOf('minimax-fast:featherless-api', 3));
    let finish!: (value: typeof otherRoute) => void;
    vi.mocked(updateProviderRouteState).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = resolve as (value: typeof otherRoute) => void;
        }),
    );
    render(<ProviderRoutesTab />);

    fireEvent.change(
      await screen.findByLabelText('Runtime weight for minimax-fast:featherless-api'),
      { target: { value: '3' } },
    );
    fireEvent.click(screen.getAllByRole('button', { name: 'Disable' })[1]);
    expect(updateProviderRouteState).toHaveBeenCalledWith('minimax-fast', otherRoute.route_id, {
      disabled: true,
    });

    // The bar is not the one saving, so it does not say so; it waits instead of
    // starting a save the write flow would ignore.
    const save = screen.getByRole('button', { name: 'Save changes to minimax-fast weights' });
    expect(save).toHaveTextContent('Save changes');
    expect(save).toBeDisabled();
    expect(
      screen.getByRole('button', { name: 'Discard changes to minimax-fast weights' }),
    ).toBeDisabled();
    fireEvent.click(save);
    expect(setRouteWeight).not.toHaveBeenCalled();

    finish({ ...otherRoute, disabled: true } as typeof otherRoute);
    await waitFor(() => expect(save).toBeEnabled());
    fireEvent.click(save);
    await waitFor(() =>
      expect(setRouteWeight).toHaveBeenCalledWith(
        'minimax-fast',
        'minimax-fast:featherless-api',
        3,
      ),
    );
    expect(setRouteWeight).toHaveBeenCalledTimes(1);
  });

  it('edits fixed route weights in place, saves each change on Save, and resets one on its click', async () => {
    const fixedRoute = { ...route, strategy: 'fixed' };
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [fixedRoute],
    });
    vi.mocked(listRouteWeights).mockResolvedValue([
      {
        model_id: 'minimax-fast',
        strategy: 'fixed',
        endpoint_id: 'minimax-fast:featherless-api',
        provider: 'featherless',
        base_url: 'https://api.featherless.ai/v1',
        yaml_weight: 1,
        override_weight: null,
        effective_weight: 1,
      },
    ]);
    vi.mocked(setRouteWeight).mockResolvedValue({
      model_id: 'minimax-fast',
      strategy: 'fixed',
      endpoint_id: 'minimax-fast:featherless-api',
      provider: 'featherless',
      base_url: 'https://api.featherless.ai/v1',
      yaml_weight: 1,
      override_weight: 3,
      effective_weight: 3,
    });
    vi.mocked(clearRouteWeight).mockResolvedValue({
      model_id: 'minimax-fast',
      strategy: 'fixed',
      endpoint_id: 'minimax-fast:featherless-api',
      provider: 'featherless',
      base_url: 'https://api.featherless.ai/v1',
      yaml_weight: 1,
      override_weight: null,
      effective_weight: 1,
    });

    render(<ProviderRoutesTab />);

    // Editable in place: no Edit step, and no save bar until something changes.
    const input = await screen.findByLabelText('Runtime weight for minimax-fast:featherless-api');
    expect(input).toHaveValue(1);
    expect(screen.queryByRole('button', { name: /^Edit .* weights$/ })).not.toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: 'Save changes to minimax-fast weights' }),
    ).not.toBeInTheDocument();
    fireEvent.change(input, { target: { value: '3' } });
    expect(setRouteWeight).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Save changes to minimax-fast weights' }));
    expect(screen.queryByRole('dialog')).toBeNull();

    await waitFor(() => {
      expect(setRouteWeight).toHaveBeenCalledWith(
        'minimax-fast',
        'minimax-fast:featherless-api',
        3,
      );
    });
    expect(setRouteWeight).toHaveBeenCalledTimes(1);
    expect(screen.getByLabelText('Runtime weight for minimax-fast:featherless-api')).toHaveValue(3);
    await waitFor(() => {
      expect(
        screen.queryByRole('button', { name: 'Save changes to minimax-fast weights' }),
      ).not.toBeInTheDocument();
    });

    // Reset goes back to the configured weight the row shows, at once.
    expect(screen.getByText('Catalog 1 · Effective 3')).toBeInTheDocument();
    fireEvent.click(
      await screen.findByRole('button', {
        name: 'Clear minimax-fast:featherless-api weight override',
      }),
    );
    expect(screen.queryByRole('dialog')).toBeNull();

    await waitFor(() => {
      expect(clearRouteWeight).toHaveBeenCalledWith('minimax-fast', 'minimax-fast:featherless-api');
    });
    expect(clearRouteWeight).toHaveBeenCalledTimes(1);
    await waitFor(() => {
      expect(screen.getByLabelText('Runtime weight for minimax-fast:featherless-api')).toHaveValue(
        1,
      );
    });
  });

  it('holds a weight Reset while that weight has an unsaved change', async () => {
    const fixedRoute = { ...route, strategy: 'fixed' };
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [fixedRoute],
    });
    vi.mocked(listRouteWeights).mockResolvedValue([
      {
        model_id: 'minimax-fast',
        strategy: 'fixed',
        endpoint_id: 'minimax-fast:featherless-api',
        provider: 'featherless',
        base_url: 'https://api.featherless.ai/v1',
        yaml_weight: 1,
        override_weight: 3,
        effective_weight: 3,
      },
    ]);

    render(<ProviderRoutesTab />);

    const reset = await screen.findByRole('button', {
      name: 'Clear minimax-fast:featherless-api weight override',
    });
    expect(reset).toBeEnabled();
    const input = screen.getByLabelText('Runtime weight for minimax-fast:featherless-api');
    // The reset would replace the weight the draft was typed against.
    fireEvent.change(input, { target: { value: '5' } });
    expect(reset).toBeDisabled();
    expect(reset).toHaveAttribute('title', 'Save or discard the unsaved changes first');

    fireEvent.click(
      screen.getByRole('button', { name: 'Discard changes to minimax-fast weights' }),
    );
    expect(input).toHaveValue(3);
    expect(reset).toBeEnabled();
    expect(clearRouteWeight).not.toHaveBeenCalled();
  });

  it('disables and enables routes of both sources the same way', async () => {
    const runtimeRoute = {
      ...route,
      route_id: 'minimax-fast:openrouter[parasail]-api',
      route_type: 'on_demand',
      provider: 'openrouter',
      upstream_provider: 'openrouter',
      openrouter_provider: 'parasail',
      key_provider: 'openrouter',
      base_url: 'https://openrouter.ai/api/v1',
      endpoint_id: 'minimax-fast:openrouter[parasail]-api',
      source: 'runtime' as const,
    };
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route, runtimeRoute],
    });
    vi.mocked(updateProviderRouteState).mockImplementation(async (_model, routeId, payload) => ({
      ...(routeId === route.route_id ? route : runtimeRoute),
      disabled: payload.disabled,
    }));

    render(<ProviderRoutesTab />);

    for (const target of [route, runtimeRoute]) {
      const row = (await screen.findAllByText(target.route_id, { selector: 'div' }))[0]
        .parentElement!.parentElement as HTMLElement;
      expect(within(row).getByRole('button', { name: 'Edit' })).toBeInTheDocument();
      expect(within(row).getByRole('button', { name: 'Delete' })).toBeInTheDocument();
      fireEvent.click(within(row).getByRole('button', { name: 'Disable' }));
      expect(screen.queryByRole('dialog')).toBeNull();
      await waitFor(() => {
        expect(updateProviderRouteState).toHaveBeenCalledWith('minimax-fast', target.route_id, {
          disabled: true,
        });
      });
      // The source label stays next to the state.
      expect(await within(row).findByText('Disabled')).toBeInTheDocument();
      expect(
        within(row).getByText(target.source === 'runtime' ? 'Runtime added' : 'Config default'),
      ).toBeInTheDocument();

      fireEvent.click(within(row).getByRole('button', { name: 'Enable' }));
      await waitFor(() => {
        expect(updateProviderRouteState).toHaveBeenCalledWith('minimax-fast', target.route_id, {
          disabled: false,
        });
      });
      await waitFor(() => {
        expect(within(row).queryByText('Disabled')).not.toBeInTheDocument();
      });
    }
    expect(setRouteWeight).not.toHaveBeenCalled();
  });

  it("shows the gateway's reason when a route change is refused", async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route],
    });
    const reason =
      "route 'minimax-fast:featherless-api' is the last enabled route of minimax-fast; " +
      'enable or add another route before you disable it';
    // The shared client reads a typed 409 as a signup conflict; the tab must not.
    vi.mocked(updateProviderRouteState).mockRejectedValue(
      new APIError('USER_ALREADY_EXISTS', reason, 409),
    );

    render(<ProviderRoutesTab />);
    fireEvent.click(await screen.findByRole('button', { name: 'Disable' }));
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(`Disable failed: ${reason}`));
    expect(screen.queryByRole('dialog')).toBeNull();
    // Nothing changed, so the row still offers Disable.
    expect(screen.getByRole('button', { name: 'Disable' })).toBeEnabled();
    expect(screen.queryByText('Disabled')).not.toBeInTheDocument();
  });

  it('treats a weight override of 0 as disabled and lets Enable clear it', async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [{ ...route, effective_weight: 0 }],
    });
    vi.mocked(listRouteWeights).mockResolvedValue([
      {
        model_id: route.model_id,
        strategy: route.strategy,
        endpoint_id: route.endpoint_id,
        provider: route.provider,
        base_url: route.base_url,
        yaml_weight: 1,
        override_weight: 0,
        effective_weight: 0,
      },
    ]);
    vi.mocked(updateProviderRouteState).mockResolvedValue({ ...route, disabled: false });

    render(<ProviderRoutesTab />);

    expect(await screen.findByText('Disabled')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Disable' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Enable' }));

    await waitFor(() => {
      expect(updateProviderRouteState).toHaveBeenCalledWith('minimax-fast', route.route_id, {
        disabled: false,
      });
    });
    expect(clearRouteWeight).not.toHaveBeenCalled();
  });

  it('deletes a config route restorably and restores it', async () => {
    const otherRoute = {
      ...route,
      route_id: 'minimax-fast:openrouter[deepinfra]-api',
      endpoint_id: 'minimax-fast:openrouter[deepinfra]-api',
      provider: 'openrouter',
      upstream_provider: 'openrouter',
      key_provider: 'openrouter',
    };
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route, otherRoute],
    });
    vi.mocked(removeProviderRoute).mockResolvedValue({
      model_id: 'minimax-fast',
      strategy: 'routewise',
      provider_options: providerOptions,
      routes: [{ ...route, removed: true }, otherRoute],
    });
    vi.mocked(restoreProviderRoute).mockResolvedValue({
      model_id: 'minimax-fast',
      strategy: 'routewise',
      provider_options: providerOptions,
      routes: [route, otherRoute],
    });

    render(<ProviderRoutesTab />);

    const row = (await screen.findAllByText(route.route_id, { selector: 'div' }))[0].parentElement!
      .parentElement as HTMLElement;
    fireEvent.click(within(row).getByRole('button', { name: 'Delete' }));

    const message = screen.getByRole('dialog').textContent!;
    expect(message).toContain('Delete config route minimax-fast:featherless-api');
    expect(message).toContain('stays deleted after restarts');
    expect(message).not.toContain('models.yaml');
    expect(message).toContain('Restore');
    expect(message).toContain('Reset config is different');
    // The model keeps another route, so nothing leaves the catalog: no password.
    expect(within(screen.getByRole('dialog')).queryByLabelText('Your password')).toBeNull();
    expect(removeProviderRoute).not.toHaveBeenCalled();
    confirmAction('Delete');
    await waitFor(() => {
      expect(removeProviderRoute).toHaveBeenCalledWith('minimax-fast', route.route_id, undefined);
    });
    expect(deleteProviderRouteCandidate).not.toHaveBeenCalled();

    expect(await screen.findByText('Deleted')).toBeInTheDocument();
    const deletedRow = (await screen.findAllByText(route.route_id, { selector: 'div' }))[0]
      .parentElement!.parentElement as HTMLElement;
    expect(within(deletedRow).queryByRole('button', { name: 'Edit' })).not.toBeInTheDocument();
    // Restore undoes the delete, so it writes on its click.
    fireEvent.click(within(deletedRow).getByRole('button', { name: 'Restore' }));
    expect(screen.queryByRole('dialog')).toBeNull();

    await waitFor(() => {
      expect(restoreProviderRoute).toHaveBeenCalledWith('minimax-fast', route.route_id);
    });
    await waitFor(() => {
      expect(screen.queryByText('Deleted')).not.toBeInTheDocument();
    });
  });

  it('removes a config model when its last route is deleted', async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route],
    });
    vi.mocked(removeProviderRoute).mockResolvedValue({
      model_id: 'minimax-fast',
      strategy: 'fixed',
      provider_options: providerOptions,
      routes: [],
    });

    render(<ProviderRoutesTab />);

    fireEvent.click(await screen.findByRole('button', { name: 'Delete' }));

    const dialog = screen.getByRole('dialog');
    const message = dialog.textContent!;
    expect(message).toContain('removed from the configuration');
    expect(message).toContain('stays gone after restarts');
    expect(message).toContain('cannot be undone');
    expect(message).toContain('Confirm with your password.');
    expect(message).not.toContain('models.yaml');
    expect(message).not.toContain('Restore');
    // The model leaves the model catalog, so the password confirms it.
    confirmAction('Delete');
    expect(await within(dialog).findByRole('alert')).toHaveTextContent(
      'Enter your password to remove this model.',
    );
    expect(removeProviderRoute).not.toHaveBeenCalled();
    fireEvent.change(within(dialog).getByLabelText('Your password'), {
      target: { value: 'admin-password' },
    });
    confirmAction('Delete');

    await waitFor(() => {
      expect(removeProviderRoute).toHaveBeenCalledWith(
        'minimax-fast',
        route.route_id,
        'admin-password',
      );
    });
    expect(deleteProviderRouteCandidate).not.toHaveBeenCalled();
    expect(toast.success).toHaveBeenCalledWith('Model removed from the configuration');
  });

  describe('deleting the last route of a catalog model', () => {
    const addedRoute = {
      ...route,
      route_id: 'minimax-fast:openrouter[parasail]-api',
      endpoint_id: 'minimax-fast:openrouter[parasail]-api',
      provider: 'openrouter',
      upstream_provider: 'openrouter',
      openrouter_provider: 'parasail',
      key_provider: 'openrouter',
      base_url: 'https://openrouter.ai/api/v1',
      deployment_type: 'provider_api' as const,
      source: 'runtime' as const,
    };
    const gone = {
      model_id: 'minimax-fast',
      strategy: 'routewise' as const,
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [],
    };
    const asked = () =>
      new APIError(
        'ADMIN_CONFIRMATION_REQUIRED',
        'Removing a model from the model catalog with its last route needs your confirmation: ' +
          'your password, or the code or single sign-on your account confirms with.',
        403,
      );

    function showRoutes(routes: ProviderRoute[]) {
      vi.mocked(listProviderRoutes).mockResolvedValue({
        provider_options: providerOptions,
        openrouter_provider_options: openRouterProviderOptions,
        routes,
      });
      vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'openrouter', keys: [] });
    }

    async function deleteAddedRoute() {
      const row = (await screen.findAllByText(addedRoute.route_id, { selector: 'div' }))[0]
        .parentElement!.parentElement as HTMLElement;
      fireEvent.click(within(row).getByRole('button', { name: 'Delete' }));
      return screen.getByRole('dialog', { name: `Delete runtime route ${addedRoute.route_id}?` });
    }

    beforeEach(() => {
      twoFactor.enabled = false;
      vi.mocked(deleteProviderRouteCandidate).mockReset();
    });

    it('confirms removing the model with the password', async () => {
      // The catalog route was deleted earlier and is still listed, to restore.
      showRoutes([{ ...route, removed: true }, addedRoute]);
      vi.mocked(deleteProviderRouteCandidate).mockResolvedValue(gone);
      render(<ProviderRoutesTab />);

      const dialog = await deleteAddedRoute();

      expect(dialog).toHaveTextContent('so the model is removed from the configuration');
      fireEvent.change(within(dialog).getByLabelText('Your password'), {
        target: { value: 'admin-password' },
      });
      confirmAction('Delete');

      await waitFor(() => {
        expect(deleteProviderRouteCandidate).toHaveBeenCalledWith(
          'minimax-fast',
          addedRoute.route_id,
          'admin-password',
        );
      });
      expect(removeProviderRoute).not.toHaveBeenCalled();
      expect(toast.success).toHaveBeenCalledWith('Model removed from the configuration');
    });

    it('lets an authenticator confirm without a password', async () => {
      twoFactor.enabled = true;
      showRoutes([{ ...route, removed: true }, addedRoute]);
      vi.mocked(deleteProviderRouteCandidate).mockResolvedValue(gone);
      render(<ProviderRoutesTab />);

      const dialog = await deleteAddedRoute();

      expect(within(dialog).queryByLabelText('Your password')).toBeNull();
      expect(
        within(dialog).getByText(/A code from your authenticator app confirms this/),
      ).toBeVisible();
      confirmAction('Delete');

      await waitFor(() => {
        expect(deleteProviderRouteCandidate).toHaveBeenCalledWith(
          'minimax-fast',
          addedRoute.route_id,
          '',
        );
      });
    });

    it('deletes a console-created model with its last route unconfirmed', async () => {
      showRoutes([addedRoute]);
      vi.mocked(deleteProviderRouteCandidate).mockResolvedValue(gone);
      render(<ProviderRoutesTab />);

      const dialog = await deleteAddedRoute();

      expect(dialog).toHaveTextContent('so the model is deleted too');
      expect(within(dialog).queryByLabelText('Your password')).toBeNull();
      confirmAction('Delete');

      await waitFor(() => {
        expect(deleteProviderRouteCandidate).toHaveBeenCalledWith(
          'minimax-fast',
          addedRoute.route_id,
          undefined,
        );
      });
      expect(toast.success).toHaveBeenCalledWith('Provider route deleted');
    });

    it('asks for the password next time once the gateway says the model is in the catalog', async () => {
      // Listed without its catalog routes, the model looks created in the console.
      showRoutes([addedRoute]);
      vi.mocked(deleteProviderRouteCandidate)
        .mockRejectedValueOnce(asked())
        .mockResolvedValueOnce(gone);
      render(<ProviderRoutesTab />);

      const first = await deleteAddedRoute();
      confirmAction('Delete');
      expect(await within(first).findByRole('alert')).toHaveTextContent(
        'Removing this model from the model catalog needs your password.',
      );
      fireEvent.click(within(first).getByRole('button', { name: 'Cancel' }));

      const second = await deleteAddedRoute();
      expect(second).toHaveTextContent('so the model is removed from the configuration');
      fireEvent.change(within(second).getByLabelText('Your password'), {
        target: { value: 'admin-password' },
      });
      confirmAction('Delete');

      await waitFor(() => expect(deleteProviderRouteCandidate).toHaveBeenCalledTimes(2));
      expect(vi.mocked(deleteProviderRouteCandidate).mock.calls).toEqual([
        ['minimax-fast', addedRoute.route_id, undefined],
        ['minimax-fast', addedRoute.route_id, 'admin-password'],
      ]);
    });

    it('asks next time when another route was deleted elsewhere meanwhile', async () => {
      const otherRoute = {
        ...route,
        route_id: 'minimax-fast:openrouter[deepinfra]-api',
        endpoint_id: 'minimax-fast:openrouter[deepinfra]-api',
      };
      // The console still lists the other route; the gateway has it deleted.
      showRoutes([route, otherRoute]);
      vi.mocked(removeProviderRoute).mockReset();
      vi.mocked(removeProviderRoute).mockRejectedValueOnce(asked()).mockResolvedValueOnce(gone);
      render(<ProviderRoutesTab />);

      const deleteRoute = async () => {
        const row = (await screen.findAllByText(route.route_id, { selector: 'div' }))[0]
          .parentElement!.parentElement as HTMLElement;
        fireEvent.click(within(row).getByRole('button', { name: 'Delete' }));
        return screen.getByRole('dialog', { name: `Delete config route ${route.route_id}?` });
      };
      const first = await deleteRoute();
      expect(within(first).queryByLabelText('Your password')).toBeNull();
      confirmAction('Delete');
      expect(await within(first).findByRole('alert')).toHaveTextContent(
        'Removing this model from the model catalog needs your password.',
      );
      fireEvent.click(within(first).getByRole('button', { name: 'Cancel' }));

      const second = await deleteRoute();
      fireEvent.change(within(second).getByLabelText('Your password'), {
        target: { value: 'admin-password' },
      });
      confirmAction('Delete');

      await waitFor(() => expect(removeProviderRoute).toHaveBeenCalledTimes(2));
      expect(vi.mocked(removeProviderRoute).mock.calls).toEqual([
        ['minimax-fast', route.route_id, undefined],
        ['minimax-fast', route.route_id, 'admin-password'],
      ]);
      expect(toast.success).toHaveBeenCalledWith('Model removed from the configuration');
    });
  });

  it('asks before deleting and does nothing when the admin cancels', async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route],
    });

    render(<ProviderRoutesTab />);

    fireEvent.click(await screen.findByRole('button', { name: 'Delete' }));

    expect(screen.getByRole('dialog')).toBeInTheDocument();
    confirmAction('Cancel');
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(removeProviderRoute).not.toHaveBeenCalled();
    expect(deleteProviderRouteCandidate).not.toHaveBeenCalled();
  });

  it('refuses to delete the offload route until it is cleared', async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route],
    });
    vi.mocked(listOffloadRoutes).mockResolvedValue({
      queue_enabled: true,
      max_wait_seconds: 30,
      offload_routes: [
        {
          model_id: route.model_id,
          route_id: route.route_id,
          wait_seconds: 5,
          engine_queue_limit: null,
          max_input_tokens: null,
          endpoint_id: route.endpoint_id,
          active: true,
          inactive_reason: null,
          updated_at: null,
          updated_by: null,
        },
      ],
    });

    render(<ProviderRoutesTab />);

    await screen.findByTestId(`offload-badge-${route.route_id}`);
    fireEvent.click(screen.getByRole('button', { name: 'Delete' }));

    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(removeProviderRoute).not.toHaveBeenCalled();
  });

  it('opens the provider route editor in a dialog', async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route],
    });
    vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'featherless', keys: [] });

    render(<ProviderRoutesTab />);

    fireEvent.click(await screen.findByRole('button', { name: 'Edit' }));

    const dialog = await screen.findByRole('dialog', { name: 'Edit provider route' });
    expect(dialog).toBeInTheDocument();
    expect(within(dialog).getByLabelText('Override provider')).toHaveAttribute(
      'data-value',
      'featherless',
    );
    expect(within(dialog).getByLabelText('Provider model ID')).toHaveValue(
      'MiniMaxAI/MiniMax-M2.5',
    );
    expect(within(dialog).getByLabelText('Local concurrency limit')).toHaveValue(1);
  });

  it('opens the add provider form in a dialog', async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [{ ...route, strategy: 'fixed' }],
    });
    vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'openrouter', keys: [] });

    render(<ProviderRoutesTab />);

    fireEvent.click(await screen.findByRole('button', { name: 'Add provider' }));

    const dialog = await screen.findByRole('dialog', { name: 'Add provider route' });
    expect(dialog).toBeInTheDocument();
    expect(within(dialog).getByLabelText('Route type')).toBeInTheDocument();
  });

  it('opens the create model form in a dialog', async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [{ ...route, strategy: 'fixed' }],
    });
    vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'openrouter', keys: [] });

    render(<ProviderRoutesTab />);

    fireEvent.click(await screen.findByRole('button', { name: 'Create model' }));

    const dialog = await screen.findByRole('dialog', { name: 'Create model' });
    expect(dialog).toBeInTheDocument();
    expect(within(dialog).getByLabelText('Model ID')).toBeInTheDocument();
  });

  it('counts the changed fields, writes nothing while typing, and saves once on Save', async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route],
    });
    vi.mocked(listProviderKeys).mockImplementation(async (provider?: string) =>
      providerKeysResponse(provider),
    );
    vi.mocked(updateProviderRoute).mockResolvedValue({
      ...route,
      provider_model_id: 'minimax/minimax-m2.5',
      source: 'override',
    });

    render(<ProviderRoutesTab />);

    fireEvent.click(await screen.findByRole('button', { name: 'Edit' }));
    fireEvent.change(screen.getByLabelText('Provider model ID'), {
      target: { value: 'minimax/minimax-m2.5' },
    });
    expect(screen.getByText('1 unsaved change')).toBeVisible();
    expect(updateProviderRoute).not.toHaveBeenCalled();

    // No review over the editor: Save writes the route.
    saveRouteEdit();
    expect(screen.getAllByRole('dialog')).toHaveLength(1);
    await waitFor(() => expect(updateProviderRoute).toHaveBeenCalledTimes(1));
    expect(vi.mocked(updateProviderRoute).mock.calls[0][2]).toMatchObject({
      provider_model_id: 'minimax/minimax-m2.5',
      base_url: route.base_url,
    });
    await waitFor(() => {
      expect(screen.queryByRole('dialog', { name: 'Edit provider route' })).not.toBeInTheDocument();
    });
  });

  it('asks before deleting a runtime route', async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [{ ...route, source: 'runtime' as const }],
    });

    render(<ProviderRoutesTab />);

    fireEvent.click(await screen.findByRole('button', { name: 'Delete' }));
    const confirm = screen.getByRole('dialog', {
      name: 'Delete runtime route minimax-fast:featherless-api?',
    });
    fireEvent.click(within(confirm).getByRole('button', { name: 'Cancel' }));
    expect(deleteProviderRouteCandidate).not.toHaveBeenCalled();
  });

  it('updates provider route target', async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route],
    });
    vi.mocked(listProviderKeys).mockImplementation(async (provider?: string) =>
      providerKeysResponse(provider),
    );
    vi.mocked(updateProviderRoute).mockResolvedValue({
      ...route,
      provider: 'featherless',
      upstream_provider: 'openrouter',
      openrouter_provider: 'parasail',
      key_provider: 'openrouter',
      base_url: 'https://openrouter.ai/api/v1',
      deployment_type: 'provider_api' as const,
      api_key_id: 'key-1',
      api_key: {
        id: 'key-1',
        provider: 'openrouter',
        label: 'staging',
        key_prefix: 'sk-or...1234',
        source: 'db',
      },
      provider_model_id: 'minimax/minimax-m2.5',
      quota_limit: null,
      concurrency_limit: 3,
      endpoint_id: 'minimax-fast:openrouter[parasail]-api',
      source: 'override',
      updated_by: '127.0.0.1',
    });

    render(<ProviderRoutesTab />);

    fireEvent.click(await screen.findByRole('button', { name: 'Edit' }));
    chooseValue(screen.getByLabelText('Override provider'), 'openrouter');
    chooseValue(screen.getByLabelText('OpenRouter routing'), 'provider:parasail');
    fireEvent.change(screen.getByLabelText('Provider model ID'), {
      target: { value: 'minimax/minimax-m2.5' },
    });
    fireEvent.change(screen.getByLabelText('Local concurrency limit'), {
      target: { value: '3' },
    });
    expect(screen.getByLabelText('OpenRouter routing')).toHaveAttribute(
      'data-value',
      'provider:parasail',
    );

    await waitFor(() => {
      expect(listProviderKeys).toHaveBeenCalledWith('openrouter');
    });

    chooseValue(screen.getByLabelText('API key'), 'key-1');
    expect(screen.getByLabelText('Base URL')).toHaveValue('https://openrouter.ai/api/v1');
    expect(updateProviderRoute).not.toHaveBeenCalled();
    saveRouteEdit();

    await waitFor(() => {
      expect(updateProviderRoute).toHaveBeenCalledWith(
        'minimax-fast',
        'minimax-fast:featherless-api',
        {
          upstream_provider: 'openrouter',
          openrouter_provider: 'parasail',
          openrouter_sort: null,
          base_url: 'https://openrouter.ai/api/v1',
          api_key_id: 'key-1',
          provider_model_id: 'minimax/minimax-m2.5',
          quota_limit: null,
          concurrency_limit: 3,
        },
      );
    });
    expect(updateProviderRoute).toHaveBeenCalledTimes(1);
    // The editor closes and the row shows the saved target.
    await waitFor(() => {
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    });
    expect(screen.getByText('OpenRouter provider: Parasail')).toBeInTheDocument();
  });

  it('verifies provider route target without applying it', async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route],
    });
    vi.mocked(listProviderKeys).mockResolvedValue({
      provider: 'openrouter',
      keys: [
        {
          id: 'key-1',
          provider: 'openrouter',
          key_prefix: 'sk-or...1234',
          label: 'staging',
          source: 'db',
          status: 'active',
          created_at: null,
          min_role: 'free',
        },
      ],
    });

    render(<ProviderRoutesTab />);

    fireEvent.click(await screen.findByRole('button', { name: 'Edit' }));
    chooseValue(screen.getByLabelText('Override provider'), 'openrouter');
    chooseValue(screen.getByLabelText('OpenRouter routing'), 'provider:parasail');
    fireEvent.change(screen.getByLabelText('Provider model ID'), {
      target: { value: 'minimax/minimax-m2.5' },
    });
    await waitFor(() => {
      expect(listProviderKeys).toHaveBeenCalledWith('openrouter');
    });
    chooseValue(screen.getByLabelText('API key'), 'key-1');
    fireEvent.click(screen.getByRole('button', { name: 'Verify' }));

    await waitFor(() => {
      expect(verifyProviderRoute).toHaveBeenCalledWith(
        'minimax-fast',
        'minimax-fast:featherless-api',
        {
          upstream_provider: 'openrouter',
          openrouter_provider: 'parasail',
          openrouter_sort: null,
          base_url: 'https://openrouter.ai/api/v1',
          api_key_id: 'key-1',
          provider_model_id: 'minimax/minimax-m2.5',
          quota_limit: null,
          concurrency_limit: 1,
        },
      );
    });
    expect(updateProviderRoute).not.toHaveBeenCalled();
    expect(await screen.findByRole('button', { name: 'Verified' })).toHaveClass('bg-emerald-600');
  });

  it('clears stale provider model ID when switching to a provider without a mapping', async () => {
    const openRouterRoute = {
      ...route,
      route_id: 'minimax-fast:openrouter[parasail]-api',
      route_type: 'on_demand',
      provider: 'openrouter',
      upstream_provider: 'openrouter',
      openrouter_provider: 'parasail',
      key_provider: 'openrouter',
      base_url: 'https://openrouter.ai/api/v1',
      deployment_type: 'provider_api' as const,
      provider_model_id: 'minimax/minimax-m2.5',
      endpoint_id: 'minimax-fast:openrouter[parasail]-api',
    };
    const tencentOption = {
      provider: 'tencent_token_plan',
      label: 'Tencent Token Plan',
      kind: 'openai_compat',
      key_provider: 'tencent_token_plan',
      default_base_url: 'https://api.lkeap.cloud.tencent.com/plan/v3',
    };
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: [...providerOptions, tencentOption],
      openrouter_provider_options: openRouterProviderOptions,
      routes: [openRouterRoute],
    });
    vi.mocked(listProviderKeys).mockResolvedValue({
      provider: 'tencent_token_plan',
      keys: [
        {
          id: 'key-tencent',
          provider: 'tencent_token_plan',
          key_prefix: 'tencent...1234',
          label: 'tencent',
          source: 'db',
          status: 'active',
          created_at: null,
          min_role: 'free',
        },
      ],
    });

    render(<ProviderRoutesTab />);

    fireEvent.click(await screen.findByRole('button', { name: 'Edit' }));
    expect(screen.getByLabelText('Provider model ID')).toHaveValue('minimax/minimax-m2.5');

    chooseValue(screen.getByLabelText('Override provider'), 'tencent_token_plan');

    expect(screen.getByLabelText('Provider model ID')).toHaveValue('');
    expect(screen.getByLabelText('Base URL')).toHaveValue(
      'https://api.lkeap.cloud.tencent.com/plan/v3',
    );
    await waitFor(() => {
      expect(listProviderKeys).toHaveBeenCalledWith('tencent_token_plan');
    });
  });

  it('submits local daily quota for quota provider overrides', async () => {
    const quotaRoute = {
      ...route,
      route_id: 'minimax-fast:chutes-api',
      route_type: 'quota',
      provider: 'chutes',
      upstream_provider: 'chutes',
      key_provider: 'chutes',
      base_url: 'https://llm.chutes.ai/v1',
      deployment_type: 'provider_api' as const,
      provider_model_id: 'MiniMaxAI/MiniMax-M2.5-TEE',
      quota_limit: 5000,
    };
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: [
        {
          provider: 'chutes',
          label: 'Chutes',
          kind: 'chutes',
          key_provider: 'chutes',
          default_base_url: 'https://llm.chutes.ai/v1',
        },
        ...providerOptions,
      ],
      openrouter_provider_options: openRouterProviderOptions,
      routes: [quotaRoute],
    });
    vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'openrouter', keys: [] });
    vi.mocked(updateProviderRoute).mockResolvedValue({
      ...quotaRoute,
      upstream_provider: 'openrouter',
      openrouter_provider: 'parasail',
      key_provider: 'openrouter',
      base_url: 'https://openrouter.ai/api/v1',
      deployment_type: 'provider_api' as const,
      provider_model_id: 'minimax/minimax-m2.5',
      quota_limit: 8000,
      source: 'override',
    });

    render(<ProviderRoutesTab />);

    fireEvent.click(await screen.findByRole('button', { name: 'Edit' }));
    chooseValue(screen.getByLabelText('Override provider'), 'openrouter');
    chooseValue(screen.getByLabelText('OpenRouter routing'), 'provider:parasail');
    fireEvent.change(screen.getByLabelText('Provider model ID'), {
      target: { value: 'minimax/minimax-m2.5' },
    });
    fireEvent.change(screen.getByLabelText('Local daily quota'), {
      target: { value: '8000' },
    });
    saveRouteEdit();

    await waitFor(() => {
      expect(updateProviderRoute).toHaveBeenCalledWith('minimax-fast', 'minimax-fast:chutes-api', {
        upstream_provider: 'openrouter',
        openrouter_provider: 'parasail',
        openrouter_sort: null,
        base_url: 'https://openrouter.ai/api/v1',
        api_key_id: null,
        provider_model_id: 'minimax/minimax-m2.5',
        quota_limit: 8000,
        concurrency_limit: null,
      });
    });
  });

  it('resets an override to the config route', async () => {
    const overrideRoute = {
      ...route,
      upstream_provider: 'openrouter',
      openrouter_provider: 'parasail',
      key_provider: 'openrouter',
      base_url: 'https://openrouter.ai/api/v1',
      deployment_type: 'provider_api' as const,
      api_key_id: 'key-1',
      api_key: {
        id: 'key-1',
        provider: 'openrouter',
        label: 'staging',
        key_prefix: 'sk-or...1234',
        source: 'db' as const,
      },
      provider_model_id: 'minimax/minimax-m2.5',
      source: 'override' as const,
    };
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [overrideRoute],
    });
    vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'openrouter', keys: [] });
    vi.mocked(deleteProviderRoute).mockResolvedValue(route);

    render(<ProviderRoutesTab />);

    fireEvent.click(await screen.findByRole('button', { name: 'Reset config' }));
    confirmAction('Reset');

    await waitFor(() => {
      expect(deleteProviderRoute).toHaveBeenCalledWith(
        'minimax-fast',
        'minimax-fast:featherless-api',
      );
    });
    await waitFor(() => {
      expect(screen.getAllByText('Configured default featherless key').length).toBeGreaterThan(0);
    });
    expect(screen.queryByText('Edit provider route')).not.toBeInTheDocument();
  });

  it('adds a runtime provider route', async () => {
    const deepinfraRoute = {
      ...route,
      route_id: 'minimax-fast:openrouter[deepinfra]-api',
      route_type: 'on_demand',
      provider: 'openrouter',
      upstream_provider: 'openrouter',
      openrouter_provider: 'deepinfra',
      key_provider: 'openrouter',
      base_url: 'https://openrouter.ai/api/v1',
      deployment_type: 'provider_api' as const,
      provider_model_id: 'minimax/minimax-m2.5',
      endpoint_id: 'minimax-fast:openrouter[deepinfra]-api',
    };
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route, deepinfraRoute],
    });
    vi.mocked(listProviderKeys).mockImplementation(async (provider?: string) =>
      providerKeysResponse(provider),
    );
    vi.mocked(createProviderRouteCandidate).mockResolvedValue({
      ...route,
      route_id: 'minimax-fast:openrouter[inceptron]-api',
      route_type: 'on_demand',
      provider: 'openrouter',
      upstream_provider: 'openrouter',
      openrouter_provider: 'inceptron',
      key_provider: 'openrouter',
      base_url: 'https://openrouter.ai/api/v1',
      deployment_type: 'provider_api' as const,
      api_key_id: 'key-1',
      api_key: {
        id: 'key-1',
        provider: 'openrouter',
        label: 'staging',
        key_prefix: 'sk-or...1234',
        source: 'db',
      },
      provider_model_id: 'minimax/minimax-m2.5',
      endpoint_id: 'minimax-fast:openrouter[inceptron]-api',
      source: 'runtime',
    });

    render(<ProviderRoutesTab />);

    fireEvent.click(await screen.findByRole('button', { name: 'Add provider' }));
    expect(screen.getByLabelText('Deployment type')).toHaveAttribute('data-value', 'provider_api');
    chooseValue(screen.getByLabelText('Deployment type'), 'provider_api');

    await waitFor(() => {
      expect(listOpenRouterProviderOptions).toHaveBeenCalledWith('minimax/minimax-m2.5');
    });
    const openRouterSelect = screen.getByLabelText('OpenRouter routing');
    await waitFor(() => {
      expect(
        within(openOptions(openRouterSelect)).getByRole('option', { name: 'Provider: Inceptron' }),
      ).toBeInTheDocument();
    });
    chooseValue(screen.getByLabelText('OpenRouter routing'), 'provider:inceptron');

    await waitFor(() => {
      expect(listProviderKeys).toHaveBeenCalledWith('openrouter');
    });

    chooseValue(screen.getByLabelText('API key'), 'key-1');
    fireEvent.click(screen.getByRole('button', { name: 'Verify' }));
    await screen.findByRole('button', { name: 'Verified' });
    expect(createProviderRouteCandidate).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Add' }));

    await waitFor(() => {
      expect(createProviderRouteCandidate).toHaveBeenCalledWith('minimax-fast', {
        route_type: 'on_demand',
        upstream_provider: 'openrouter',
        openrouter_provider: 'inceptron',
        openrouter_sort: null,
        base_url: 'https://openrouter.ai/api/v1',
        deployment_type: 'provider_api' as const,
        api_key_id: 'key-1',
        provider_model_id: 'minimax/minimax-m2.5',
        quota_limit: null,
        concurrency_limit: null,
        weight: 1,
        capabilities: ROUTE_CAPABILITIES,
      });
    });
    expect(await screen.findByText('Runtime added')).toBeInTheDocument();
  });

  it('offers discovered OpenRouter pins for a quota route the policy allows', async () => {
    // This deployment's policy lets OpenRouter carry a quota route.
    const quotaCapableOptions = providerOptions.map((option) => {
      if (option.provider !== 'openrouter') return option;
      return {
        ...option,
        route_types: ['on_demand' as const, 'quota' as const, 'concurrency' as const],
      };
    });
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: quotaCapableOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route],
    });
    vi.mocked(listProviderKeys).mockImplementation(async (provider?: string) =>
      providerKeysResponse(provider),
    );

    render(<ProviderRoutesTab />);

    fireEvent.click(await screen.findByRole('button', { name: 'Add provider' }));
    chooseValue(screen.getByLabelText('Route type'), 'quota');

    const providerSelect = screen.getByLabelText('Provider');
    expect(providerSelect).toHaveAttribute('data-value', 'openrouter');
    const routingSelect = screen.getByLabelText('OpenRouter routing');
    // A quota route is metered against one provider, so the discovered pins
    // are the choices; Auto is not, and Custom stays as the escape hatch.
    expect(routingSelect).toHaveAttribute('data-value', 'provider:deepinfra');
    expect(
      within(openOptions(routingSelect)).getByRole('option', { name: 'Provider: DeepInfra' }),
    ).toBeInTheDocument();
    expect(
      within(openOptions(routingSelect)).getByRole('option', { name: 'Provider: Parasail' }),
    ).toBeInTheDocument();
    expect(
      within(openOptions(routingSelect)).queryByRole('option', { name: 'Auto' }),
    ).not.toBeInTheDocument();
    expect(
      within(openOptions(routingSelect)).getByRole('option', { name: /^Custom/ }),
    ).toBeInTheDocument();
  });

  it('adds a runtime OpenRouter provider route as concurrency', async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route],
    });
    vi.mocked(listProviderKeys).mockImplementation(async (provider?: string) =>
      providerKeysResponse(provider),
    );
    vi.mocked(createProviderRouteCandidate).mockResolvedValue({
      ...route,
      route_id: 'minimax-fast:openrouter[parasail]-api',
      route_type: 'concurrency',
      provider: 'openrouter',
      upstream_provider: 'openrouter',
      openrouter_provider: 'parasail',
      key_provider: 'openrouter',
      base_url: 'https://openrouter.ai/api/v1',
      deployment_type: 'provider_api' as const,
      api_key_id: 'key-1',
      api_key: {
        id: 'key-1',
        provider: 'openrouter',
        label: 'staging',
        key_prefix: 'sk-or...1234',
        source: 'db',
      },
      provider_model_id: 'minimax/minimax-m2.5',
      quota_limit: null,
      concurrency_limit: 2,
      endpoint_id: 'minimax-fast:openrouter[parasail]-api',
      source: 'runtime',
    });

    render(<ProviderRoutesTab />);

    fireEvent.click(await screen.findByRole('button', { name: 'Add provider' }));
    chooseValue(screen.getByLabelText('Route type'), 'concurrency');

    const providerSelect = screen.getByLabelText('Provider');
    expect(providerSelect).toHaveAttribute('data-value', 'openrouter');
    expect(
      within(openOptions(providerSelect)).getByRole('option', { name: 'OpenRouter' }),
    ).toBeInTheDocument();
    const routingSelect = screen.getByLabelText('OpenRouter routing');
    expect(routingSelect).toHaveAttribute('data-value', 'provider:deepinfra');
    expect(
      within(openOptions(routingSelect)).queryByRole('option', { name: 'Auto' }),
    ).not.toBeInTheDocument();
    expect(
      within(openOptions(routingSelect)).queryByRole('option', { name: 'Sort by price' }),
    ).not.toBeInTheDocument();

    fireEvent.change(screen.getByLabelText('Provider model ID'), {
      target: { value: 'minimax/minimax-m2.5' },
    });
    chooseValue(routingSelect, 'provider:parasail');
    fireEvent.change(screen.getByLabelText('Concurrency limit'), {
      target: { value: '2' },
    });

    await waitFor(() => {
      expect(listProviderKeys).toHaveBeenCalledWith('openrouter');
    });

    chooseValue(screen.getByLabelText('API key'), 'key-1');
    expect(createProviderRouteCandidate).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Add' }));

    await waitFor(() => {
      expect(createProviderRouteCandidate).toHaveBeenCalledWith('minimax-fast', {
        route_type: 'concurrency',
        upstream_provider: 'openrouter',
        openrouter_provider: 'parasail',
        openrouter_sort: null,
        base_url: 'https://openrouter.ai/api/v1',
        deployment_type: 'provider_api' as const,
        api_key_id: 'key-1',
        provider_model_id: 'minimax/minimax-m2.5',
        quota_limit: null,
        concurrency_limit: 2,
        weight: 1,
        capabilities: ROUTE_CAPABILITIES,
      });
    });
    expect(await screen.findByText('Runtime added')).toBeInTheDocument();
  });

  it('keeps OpenRouter endpoint variant pins from discovery', async () => {
    const deepinfraRoute = {
      ...route,
      route_id: 'minimax-fast:openrouter[deepinfra]-api',
      route_type: 'on_demand',
      provider: 'openrouter',
      upstream_provider: 'openrouter',
      openrouter_provider: 'deepinfra',
      key_provider: 'openrouter',
      base_url: 'https://openrouter.ai/api/v1',
      deployment_type: 'provider_api' as const,
      provider_model_id: 'minimax/minimax-m2.5',
      endpoint_id: 'minimax-fast:openrouter[deepinfra]-api',
    };
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route, deepinfraRoute],
    });
    vi.mocked(listOpenRouterProviderOptions).mockResolvedValue({
      provider_model_id: 'minimax/minimax-m2.5',
      providers: [
        { provider: 'minimax/fp8', label: 'MiniMax Fp8' },
        { provider: 'minimax/highspeed', label: 'MiniMax Highspeed' },
      ],
    });
    vi.mocked(listProviderKeys).mockImplementation(async (provider?: string) =>
      providerKeysResponse(provider),
    );
    vi.mocked(createProviderRouteCandidate).mockResolvedValue({
      ...route,
      route_id: 'minimax-fast:openrouter[minimax/highspeed]-api',
      route_type: 'on_demand',
      provider: 'openrouter',
      upstream_provider: 'openrouter',
      openrouter_provider: 'minimax/highspeed',
      key_provider: 'openrouter',
      base_url: 'https://openrouter.ai/api/v1',
      deployment_type: 'provider_api' as const,
      api_key_id: 'key-1',
      api_key: {
        id: 'key-1',
        provider: 'openrouter',
        label: 'staging',
        key_prefix: 'sk-or...1234',
        source: 'db',
      },
      provider_model_id: 'minimax/minimax-m2.5',
      endpoint_id: 'minimax-fast:openrouter[minimax/highspeed]-api',
      source: 'runtime',
    });

    render(<ProviderRoutesTab />);

    fireEvent.click(await screen.findByRole('button', { name: 'Add provider' }));

    const openRouterSelect = screen.getByLabelText('OpenRouter routing');
    await waitFor(() => {
      expect(
        within(openOptions(openRouterSelect)).getByRole('option', {
          name: 'Provider: MiniMax Highspeed',
        }),
      ).toBeInTheDocument();
    });
    chooseValue(openRouterSelect, 'provider:minimax/highspeed');

    await waitFor(() => {
      expect(listProviderKeys).toHaveBeenCalledWith('openrouter');
    });

    chooseValue(screen.getByLabelText('API key'), 'key-1');
    expect(createProviderRouteCandidate).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Add' }));

    await waitFor(() => {
      expect(createProviderRouteCandidate).toHaveBeenCalledWith('minimax-fast', {
        route_type: 'on_demand',
        upstream_provider: 'openrouter',
        openrouter_provider: 'minimax/highspeed',
        openrouter_sort: null,
        base_url: 'https://openrouter.ai/api/v1',
        deployment_type: 'provider_api' as const,
        api_key_id: 'key-1',
        provider_model_id: 'minimax/minimax-m2.5',
        quota_limit: null,
        concurrency_limit: null,
        weight: 1,
        capabilities: ROUTE_CAPABILITIES,
      });
    });
  });

  it('updates a runtime OpenRouter concurrency limit in place on Save', async () => {
    const runtimeRoute = {
      ...route,
      route_id: 'minimax-fast:openrouter[parasail]-api',
      route_type: 'concurrency',
      provider: 'openrouter',
      upstream_provider: 'openrouter',
      openrouter_provider: 'parasail',
      key_provider: 'openrouter',
      base_url: 'https://openrouter.ai/api/v1',
      deployment_type: 'provider_api' as const,
      api_key_id: 'key-1',
      api_key: {
        id: 'key-1',
        provider: 'openrouter',
        label: 'staging',
        key_prefix: 'sk-or...1234',
        source: 'db' as const,
      },
      provider_model_id: 'minimax/minimax-m2.5',
      quota_limit: null,
      concurrency_limit: 2,
      endpoint_id: 'minimax-fast:openrouter[parasail]-api',
      source: 'runtime' as const,
    };
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route, runtimeRoute],
    });
    vi.mocked(updateProviderRouteCandidate).mockResolvedValue({
      ...runtimeRoute,
      concurrency_limit: 4,
    });

    render(<ProviderRoutesTab />);

    const limitInput = await screen.findByLabelText(
      'Concurrency limit for minimax-fast:openrouter[parasail]-api',
    );
    expect(limitInput).toHaveValue(2);
    expect(
      screen.queryByLabelText('Concurrency limit for minimax-fast:featherless-api'),
    ).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^Save changes to / })).not.toBeInTheDocument();

    fireEvent.change(limitInput, { target: { value: '4' } });
    expect(updateProviderRouteCandidate).not.toHaveBeenCalled();
    fireEvent.click(
      screen.getByRole('button', {
        name: 'Save changes to minimax-fast:openrouter[parasail]-api concurrency limit',
      }),
    );
    expect(screen.queryByRole('dialog')).toBeNull();

    await waitFor(() => {
      expect(updateProviderRouteCandidate).toHaveBeenCalledWith(
        'minimax-fast',
        'minimax-fast:openrouter[parasail]-api',
        { concurrency_limit: 4 },
      );
    });
    expect(updateProviderRouteCandidate).toHaveBeenCalledTimes(1);
    await waitFor(() => {
      expect(screen.queryByRole('button', { name: /^Save changes to / })).not.toBeInTheDocument();
    });
    expect(
      screen.getByLabelText('Concurrency limit for minimax-fast:openrouter[parasail]-api'),
    ).toHaveValue(4);
  });

  it('creates a runtime model with an initial provider route', async () => {
    const createdRoute = {
      ...route,
      model_id: 'deepseek-v4-flash',
      strategy: 'fixed',
      route_id: 'deepseek-v4-flash:openrouter-api',
      route_type: 'on_demand',
      provider: 'openrouter',
      upstream_provider: 'openrouter',
      openrouter_provider: null,
      key_provider: 'openrouter',
      base_url: 'https://openrouter.ai/api/v1',
      deployment_type: 'provider_api' as const,
      api_key_id: 'key-1',
      api_key: {
        id: 'key-1',
        provider: 'openrouter',
        label: 'staging',
        key_prefix: 'sk-or...1234',
        source: 'db' as const,
      },
      provider_model_id: 'deepseek/deepseek-v4-flash',
      endpoint_id: 'deepseek-v4-flash:openrouter-api',
      source: 'runtime' as const,
    };
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route],
    });
    vi.mocked(listProviderKeys).mockImplementation(async (provider?: string) =>
      providerKeysResponse(provider),
    );
    vi.mocked(createProviderRouteModel).mockResolvedValue(createdRoute);

    render(<ProviderRoutesTab />);

    fireEvent.click(await screen.findByRole('button', { name: 'Create model' }));
    // A new model starts on fixed routing, which takes on_demand routes alone,
    // and its only route takes every request whatever its weight.
    expect(screen.getByLabelText('Route type')).toHaveTextContent('On-demand');
    expect(screen.queryByRole('combobox', { name: 'Route type' })).not.toBeInTheDocument();
    expect(screen.queryByLabelText('Fixed weight')).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('Model ID'), {
      target: { value: 'deepseek-v4-flash' },
    });
    fireEvent.change(screen.getByLabelText('Provider model ID'), {
      target: { value: 'deepseek/deepseek-v4-flash' },
    });
    fillRuntimeModelPricing();
    fillRuntimeModelCapabilities();

    await waitFor(() => {
      expect(listProviderKeys).toHaveBeenCalledWith('openrouter');
    });

    chooseValue(screen.getByLabelText('API key'), 'key-1');
    fireEvent.click(screen.getByRole('button', { name: 'Verify' }));
    await screen.findByRole('button', { name: 'Verified' });
    expect(createProviderRouteModel).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Create' }));

    await waitFor(() => {
      expect(createProviderRouteModel).toHaveBeenCalledWith({
        model_id: 'deepseek-v4-flash',
        strategy: 'fixed',
        required_role: 'admin',
        route_type: 'on_demand',
        upstream_provider: 'openrouter',
        openrouter_provider: null,
        openrouter_sort: null,
        base_url: 'https://openrouter.ai/api/v1',
        deployment_type: 'provider_api' as const,
        api_key_id: 'key-1',
        provider_model_id: 'deepseek/deepseek-v4-flash',
        quota_limit: null,
        concurrency_limit: null,
        weight: 1,
        currency: 'USD',
        prices: {
          prompt: '0.14',
          completion: '0.28',
        },
        capabilities: RUNTIME_MODEL_CAPABILITIES,
      });
    });
    expect(await screen.findByText('deepseek-v4-flash')).toBeInTheDocument();
    expect(await screen.findByText('Runtime added')).toBeInTheDocument();
  });

  it('creates a runtime model with an initial OpenRouter concurrency route', async () => {
    const createdRoute = {
      ...route,
      model_id: 'deepseek-v4-flash',
      strategy: 'routewise',
      route_id: 'deepseek-v4-flash:openrouter[parasail]-api',
      route_type: 'concurrency',
      provider: 'openrouter',
      upstream_provider: 'openrouter',
      openrouter_provider: 'parasail',
      key_provider: 'openrouter',
      base_url: 'https://openrouter.ai/api/v1',
      deployment_type: 'provider_api' as const,
      api_key_id: 'key-1',
      api_key: {
        id: 'key-1',
        provider: 'openrouter',
        label: 'staging',
        key_prefix: 'sk-or...1234',
        source: 'db' as const,
      },
      provider_model_id: 'deepseek/deepseek-v4-flash',
      quota_limit: null,
      concurrency_limit: 2,
      endpoint_id: 'deepseek-v4-flash:openrouter[parasail]-api',
      source: 'runtime' as const,
    };
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route],
    });
    vi.mocked(listProviderKeys).mockImplementation(async (provider?: string) =>
      providerKeysResponse(provider),
    );
    vi.mocked(createProviderRouteModel).mockResolvedValue(createdRoute);

    render(<ProviderRoutesTab />);

    fireEvent.click(await screen.findByRole('button', { name: 'Create model' }));
    fireEvent.change(screen.getByLabelText('Model ID'), {
      target: { value: 'deepseek-v4-flash' },
    });
    chooseValue(screen.getByLabelText('Initial routing policy'), 'routewise');
    chooseValue(screen.getByLabelText('Route type'), 'concurrency');
    chooseValue(screen.getByLabelText('Provider'), 'openrouter');
    const routingSelect = screen.getByLabelText('OpenRouter routing');
    expect(routingSelect).toHaveAttribute('data-value', 'provider:deepinfra');
    expect(
      within(openOptions(routingSelect)).queryByRole('option', { name: 'Auto' }),
    ).not.toBeInTheDocument();
    expect(
      within(openOptions(routingSelect)).queryByRole('option', { name: 'Sort by price' }),
    ).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('Provider model ID'), {
      target: { value: 'deepseek/deepseek-v4-flash' },
    });
    chooseValue(routingSelect, 'provider:parasail');
    fireEvent.change(screen.getByLabelText('Concurrency limit'), {
      target: { value: '2' },
    });
    fillRuntimeModelPricing();
    fillRuntimeModelCapabilities();

    await waitFor(() => {
      expect(listProviderKeys).toHaveBeenCalledWith('openrouter');
    });

    chooseValue(screen.getByLabelText('API key'), 'key-1');
    expect(createProviderRouteModel).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Create' }));

    await waitFor(() => {
      expect(createProviderRouteModel).toHaveBeenCalledWith({
        model_id: 'deepseek-v4-flash',
        strategy: 'routewise',
        required_role: 'admin',
        route_type: 'concurrency',
        upstream_provider: 'openrouter',
        openrouter_provider: 'parasail',
        openrouter_sort: null,
        base_url: 'https://openrouter.ai/api/v1',
        deployment_type: 'provider_api' as const,
        api_key_id: 'key-1',
        provider_model_id: 'deepseek/deepseek-v4-flash',
        quota_limit: null,
        concurrency_limit: 2,
        weight: 1,
        currency: 'USD',
        prices: {
          prompt: '0.14',
          completion: '0.28',
        },
        capabilities: RUNTIME_MODEL_CAPABILITIES,
      });
    });
    expect(await screen.findByText('deepseek-v4-flash')).toBeInTheDocument();
    expect(await screen.findByText('Runtime added')).toBeInTheDocument();
  });

  it('offers a route type choice only under the routewise policy', async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route],
    });
    vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'openrouter', keys: [] });

    render(<ProviderRoutesTab />);

    fireEvent.click(await screen.findByRole('button', { name: 'Create model' }));
    expect(screen.queryByRole('combobox', { name: 'Route type' })).not.toBeInTheDocument();

    chooseValue(screen.getByLabelText('Initial routing policy'), 'routewise');
    const routeTypeSelect = screen.getByRole('combobox', { name: 'Route type' });
    expect(
      within(openOptions(routeTypeSelect))
        .getAllByRole('option')
        .map((option) => option.textContent),
    ).toEqual(['On-demand', 'Quota', 'Concurrency']);
    chooseValue(routeTypeSelect, 'quota');

    chooseValue(screen.getByLabelText('Initial routing policy'), 'fixed');
    expect(screen.queryByRole('combobox', { name: 'Route type' })).not.toBeInTheDocument();
    expect(screen.getByLabelText('Route type')).toHaveTextContent('On-demand');
  });

  it('verifies a runtime model without creating it', async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route],
    });
    vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'openrouter', keys: [] });

    render(<ProviderRoutesTab />);

    fireEvent.click(await screen.findByRole('button', { name: 'Create model' }));
    fireEvent.change(screen.getByLabelText('Model ID'), {
      target: { value: 'deepseek-v4-flash' },
    });
    chooseValue(screen.getByLabelText('Initial routing policy'), 'routewise');
    fireEvent.change(screen.getByLabelText('Provider model ID'), {
      target: { value: 'deepseek/deepseek-v4-flash' },
    });
    fillRuntimeModelPricing();
    fillRuntimeModelCapabilities();
    fireEvent.click(screen.getByRole('button', { name: 'Verify' }));

    await waitFor(() => {
      expect(verifyProviderRouteModel).toHaveBeenCalledWith({
        model_id: 'deepseek-v4-flash',
        strategy: 'routewise',
        required_role: 'admin',
        route_type: 'on_demand',
        upstream_provider: 'openrouter',
        openrouter_provider: null,
        openrouter_sort: null,
        base_url: 'https://openrouter.ai/api/v1',
        deployment_type: 'provider_api' as const,
        api_key_id: null,
        provider_model_id: 'deepseek/deepseek-v4-flash',
        quota_limit: null,
        concurrency_limit: null,
        weight: 1,
        currency: 'USD',
        prices: {
          prompt: '0.14',
          completion: '0.28',
        },
        capabilities: RUNTIME_MODEL_CAPABILITIES,
      });
    });
    expect(createProviderRouteModel).not.toHaveBeenCalled();
    expect(await screen.findByRole('button', { name: 'Verified' })).toHaveClass('bg-emerald-600');
  });

  it('creates a runtime model with native CNY prices, sent in CNY', async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route],
    });
    vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'openrouter', keys: [] });
    vi.mocked(createProviderRouteModel).mockResolvedValue({
      ...route,
      model_id: 'deepseek-v4-flash',
      strategy: 'fixed',
      route_id: 'deepseek-v4-flash:openrouter-api',
      route_type: 'on_demand',
      provider: 'openrouter',
      upstream_provider: 'openrouter',
      key_provider: 'openrouter',
      base_url: 'https://openrouter.ai/api/v1',
      provider_model_id: 'deepseek/deepseek-v4-flash',
      endpoint_id: 'deepseek-v4-flash:openrouter-api',
      source: 'runtime' as const,
    });

    render(
      <SiteConfigProvider initialConfig={{ ...buildTimeSiteConfig, accounting: CNY_ACCOUNTING }}>
        <ProviderRoutesTab />
      </SiteConfigProvider>,
    );

    fireEvent.click(await screen.findByRole('button', { name: 'Create model' }));
    fireEvent.change(screen.getByLabelText('Model ID'), {
      target: { value: 'deepseek-v4-flash' },
    });
    fireEvent.change(screen.getByLabelText('Provider model ID'), {
      target: { value: 'deepseek/deepseek-v4-flash' },
    });
    // The runtime is CNY, so the form asks for native prices, not USD ones.
    expect(screen.queryByLabelText('Prompt $/M')).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('Prompt ¥/M'), { target: { value: '1' } });
    fireEvent.change(screen.getByLabelText('Completion ¥/M'), { target: { value: '4' } });
    fireEvent.change(screen.getByLabelText('Cache read ¥/M'), { target: { value: '0.02' } });
    fillRuntimeModelCapabilities();

    // Typing writes nothing; the create form writes in place on Create, with
    // no separate review dialog stacked over it.
    expect(createProviderRouteModel).not.toHaveBeenCalled();
    expect(
      screen.queryByRole('dialog', { name: 'Create model deepseek-v4-flash?' }),
    ).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Create' }));

    await waitFor(() => expect(createProviderRouteModel).toHaveBeenCalledTimes(1));
    const payload = vi.mocked(createProviderRouteModel).mock.calls[0][0];
    expect(payload).toMatchObject({
      model_id: 'deepseek-v4-flash',
      currency: 'CNY',
      prices: { prompt: '1', completion: '4', input_cache_reads: '0.02' },
      capabilities: RUNTIME_MODEL_CAPABILITIES,
    });
    // The native prices are what is sent: no legacy USD tariff is derived from them.
    expect(payload).not.toHaveProperty('pricing');
    // The form closes on success, and the new model is routed.
    await waitFor(() =>
      expect(screen.queryByRole('dialog', { name: 'Create model' })).not.toBeInTheDocument(),
    );
    expect(await screen.findByText('deepseek-v4-flash')).toBeInTheDocument();
  });

  it('threads create-model visibility into the payload', async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route],
    });
    vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'openrouter', keys: [] });

    render(<ProviderRoutesTab />);

    fireEvent.click(await screen.findByRole('button', { name: 'Create model' }));
    fireEvent.change(screen.getByLabelText('Model ID'), {
      target: { value: 'deepseek-v4-flash' },
    });
    chooseValue(screen.getByLabelText('Visibility'), 'free');
    fireEvent.change(screen.getByLabelText('Provider model ID'), {
      target: { value: 'deepseek/deepseek-v4-flash' },
    });
    fillRuntimeModelPricing();
    fillRuntimeModelCapabilities();
    fireEvent.click(screen.getByRole('button', { name: 'Verify' }));

    await waitFor(() => {
      expect(verifyProviderRouteModel).toHaveBeenCalledWith(
        expect.objectContaining({
          model_id: 'deepseek-v4-flash',
          required_role: 'free',
        }),
      );
    });
  });

  it('keeps a new model unsubmittable until every capability is answered', async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route],
    });
    vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'openrouter', keys: [] });

    render(<ProviderRoutesTab />);

    fireEvent.click(await screen.findByRole('button', { name: 'Create model' }));
    fireEvent.change(screen.getByLabelText('Model ID'), {
      target: { value: 'deepseek-v4-flash' },
    });
    fireEvent.change(screen.getByLabelText('Provider model ID'), {
      target: { value: 'deepseek/deepseek-v4-flash' },
    });
    fillRuntimeModelPricing();

    const create = screen.getByRole('button', { name: 'Create' });
    const verify = screen.getByRole('button', { name: 'Verify' });
    expect(screen.getByLabelText('Image input')).toHaveAttribute('data-value', '');
    expect(screen.getByLabelText('Tool calling')).toHaveAttribute('data-value', '');
    expect(create).toBeDisabled();
    expect(verify).toBeDisabled();

    fireEvent.change(screen.getByLabelText('Context length (tokens)'), {
      target: { value: '65536' },
    });
    fireEvent.change(screen.getByLabelText('Max output (tokens)'), {
      target: { value: '8192' },
    });
    chooseValue(screen.getByLabelText('Image input'), 'no');
    // Unanswered is not "no": leaving tool calling unset still blocks the form.
    expect(create).toBeDisabled();

    chooseValue(screen.getByLabelText('Tool calling'), 'no');
    expect(create).toBeEnabled();
    fireEvent.click(verify);

    await waitFor(() => {
      expect(verifyProviderRouteModel).toHaveBeenCalledWith(
        expect.objectContaining({
          capabilities: {
            context_length: 65536,
            max_output_length: 8192,
            input_modalities: ['text'],
            supports_tools: false,
          },
        }),
      );
    });
  });

  it('refuses a max output larger than the context length', async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route],
    });
    vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'openrouter', keys: [] });

    render(<ProviderRoutesTab />);

    fireEvent.click(await screen.findByRole('button', { name: 'Create model' }));
    fireEvent.change(screen.getByLabelText('Model ID'), {
      target: { value: 'deepseek-v4-flash' },
    });
    fireEvent.change(screen.getByLabelText('Provider model ID'), {
      target: { value: 'deepseek/deepseek-v4-flash' },
    });
    fillRuntimeModelPricing();
    fillRuntimeModelCapabilities();
    expect(screen.getByRole('button', { name: 'Create' })).toBeEnabled();

    fireEvent.change(screen.getByLabelText('Max output (tokens)'), {
      target: { value: '262144' },
    });

    expect(screen.getByText('Max output cannot exceed the context length.')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Create' })).toBeDisabled();
  });

  it.each([
    ['Context length (tokens)', '128e3'],
    ['Context length (tokens)', '0'],
    ['Context length (tokens)', '20000000'],
    ['Max output (tokens)', '1.5'],
  ])('says which field blocks Create when %s is %s', async (label, value) => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route],
    });
    vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'openrouter', keys: [] });

    render(<ProviderRoutesTab />);

    fireEvent.click(await screen.findByRole('button', { name: 'Create model' }));
    fireEvent.change(screen.getByLabelText('Model ID'), {
      target: { value: 'deepseek-v4-flash' },
    });
    fireEvent.change(screen.getByLabelText('Provider model ID'), {
      target: { value: 'deepseek/deepseek-v4-flash' },
    });
    fillRuntimeModelPricing();
    fillRuntimeModelCapabilities();
    expect(screen.queryByText(/Enter a whole number of tokens/)).not.toBeInTheDocument();

    fireEvent.change(screen.getByLabelText(label), { target: { value } });

    expect(
      screen.getByText('Enter a whole number of tokens from 1 to 10,000,000.'),
    ).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Create' })).toBeDisabled();
  });

  it("asks for an added route's own capabilities, starting from the first route's", async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route],
    });
    vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'openrouter', keys: [] });

    render(<ProviderRoutesTab />);

    fireEvent.click(await screen.findByRole('button', { name: 'Add provider' }));
    await screen.findByRole('dialog', { name: 'Add provider route' });
    expect(screen.getByLabelText('Context length (tokens)')).toHaveValue(196608);
    expect(screen.getByLabelText('Max output (tokens)')).toHaveValue(8192);
    expect(screen.getByLabelText('Image input')).toHaveAttribute('data-value', 'no');
    expect(screen.getByLabelText('Tool calling')).toHaveAttribute('data-value', 'yes');

    fireEvent.change(screen.getByLabelText('Context length (tokens)'), {
      target: { value: '0' },
    });
    expect(
      screen.getByText('Enter a whole number of tokens from 1 to 10,000,000.'),
    ).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Add' })).toBeDisabled();
  });

  it('does not filter create-model providers by the selected model routes', async () => {
    const chutesOption = {
      provider: 'chutes',
      label: 'Chutes',
      kind: 'chutes',
      key_provider: 'chutes',
      default_base_url: 'https://llm.chutes.ai/v1',
    };
    const quotaRoute = {
      ...route,
      route_id: 'minimax-fast:chutes-api',
      route_type: 'quota',
      provider: 'chutes',
      upstream_provider: 'chutes',
      key_provider: 'chutes',
      base_url: 'https://llm.chutes.ai/v1',
      deployment_type: 'provider_api' as const,
      provider_model_id: 'MiniMaxAI/MiniMax-M2.5-TEE',
      quota_limit: 5000,
      endpoint_id: 'minimax-fast:chutes-api',
    };
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: [chutesOption, ...providerOptions],
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route, quotaRoute],
    });
    vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'openrouter', keys: [] });

    render(<ProviderRoutesTab />);

    fireEvent.click(await screen.findByRole('button', { name: 'Create model' }));
    chooseValue(screen.getByLabelText('Initial routing policy'), 'routewise');
    chooseValue(screen.getByLabelText('Route type'), 'quota');

    const providerSelect = screen.getByLabelText('Provider');
    expect(providerSelect).toHaveAttribute('data-value', 'chutes');
    expect(
      within(openOptions(providerSelect)).getByRole('option', { name: 'Chutes' }),
    ).toBeInTheDocument();
    expect(screen.getByLabelText('Base URL')).toHaveValue('https://llm.chutes.ai/v1');
  });

  it('verifies a runtime provider route without adding it', async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route],
    });
    vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'openrouter', keys: [] });

    render(<ProviderRoutesTab />);

    fireEvent.click(await screen.findByRole('button', { name: 'Add provider' }));
    fireEvent.change(screen.getByLabelText('Provider model ID'), {
      target: { value: 'minimax/minimax-m2.5' },
    });
    chooseValue(screen.getByLabelText('OpenRouter routing'), 'sort:throughput');
    fireEvent.click(screen.getByRole('button', { name: 'Verify' }));

    await waitFor(() => {
      expect(verifyProviderRouteCandidate).toHaveBeenCalledWith('minimax-fast', {
        route_type: 'on_demand',
        upstream_provider: 'openrouter',
        openrouter_provider: null,
        openrouter_sort: 'throughput',
        base_url: 'https://openrouter.ai/api/v1',
        deployment_type: 'provider_api' as const,
        api_key_id: null,
        provider_model_id: 'minimax/minimax-m2.5',
        quota_limit: null,
        concurrency_limit: null,
        weight: 1,
        capabilities: ROUTE_CAPABILITIES,
      });
    });
    expect(createProviderRouteCandidate).not.toHaveBeenCalled();
    expect(await screen.findByRole('button', { name: 'Verified' })).toHaveClass('bg-emerald-600');
  });

  it('adds a runtime OpenRouter route with a custom provider slug', async () => {
    const autoRoute = {
      ...route,
      route_id: 'minimax-fast:openrouter-api',
      route_type: 'on_demand',
      provider: 'openrouter',
      upstream_provider: 'openrouter',
      openrouter_provider: null,
      key_provider: 'openrouter',
      base_url: 'https://openrouter.ai/api/v1',
      deployment_type: 'provider_api' as const,
      provider_model_id: 'minimax/minimax-m2.5',
      endpoint_id: 'minimax-fast:openrouter-api',
    };
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: [{ provider: 'parasail', label: 'Parasail' }],
      routes: [route, autoRoute],
    });
    vi.mocked(listProviderKeys).mockResolvedValue({
      provider: 'openrouter',
      keys: [
        {
          id: 'key-1',
          provider: 'openrouter',
          key_prefix: 'sk-or...1234',
          label: 'staging',
          source: 'db',
          status: 'active',
          created_at: null,
          min_role: 'free',
        },
      ],
    });
    vi.mocked(createProviderRouteCandidate).mockResolvedValue({
      ...autoRoute,
      route_id: 'minimax-fast:openrouter[novita]-api',
      openrouter_provider: 'novita',
      api_key_id: 'key-1',
      api_key: {
        id: 'key-1',
        provider: 'openrouter',
        label: 'staging',
        key_prefix: 'sk-or...1234',
        source: 'db',
      },
      endpoint_id: 'minimax-fast:openrouter[novita]-api',
      source: 'runtime',
    });

    render(<ProviderRoutesTab />);

    fireEvent.click(await screen.findByRole('button', { name: 'Add provider' }));
    chooseValue(screen.getByLabelText('OpenRouter routing'), 'provider:__custom__');
    fireEvent.change(screen.getByLabelText('Custom OpenRouter provider'), {
      target: { value: 'novita' },
    });

    await waitFor(() => {
      expect(listProviderKeys).toHaveBeenCalledWith('openrouter');
    });
    chooseValue(screen.getByLabelText('API key'), 'key-1');
    fireEvent.click(screen.getByRole('button', { name: 'Verify' }));
    await screen.findByRole('button', { name: 'Verified' });
    expect(createProviderRouteCandidate).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Add' }));

    await waitFor(() => {
      expect(createProviderRouteCandidate).toHaveBeenCalledWith('minimax-fast', {
        route_type: 'on_demand',
        upstream_provider: 'openrouter',
        openrouter_provider: 'novita',
        openrouter_sort: null,
        base_url: 'https://openrouter.ai/api/v1',
        deployment_type: 'provider_api' as const,
        api_key_id: 'key-1',
        provider_model_id: 'minimax/minimax-m2.5',
        quota_limit: null,
        concurrency_limit: null,
        weight: 1,
        capabilities: ROUTE_CAPABILITIES,
      });
    });
  });

  it('adds an auto OpenRouter route with a sort policy', async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route],
    });
    vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'openrouter', keys: [] });
    vi.mocked(createProviderRouteCandidate).mockResolvedValue({
      ...route,
      route_id: 'minimax-fast:openrouter-api',
      route_type: 'on_demand',
      provider: 'openrouter',
      upstream_provider: 'openrouter',
      openrouter_provider: null,
      openrouter_sort: 'throughput',
      key_provider: 'openrouter',
      base_url: 'https://openrouter.ai/api/v1',
      deployment_type: 'provider_api' as const,
      provider_model_id: 'minimax/minimax-m2.5',
      endpoint_id: 'minimax-fast:openrouter-api',
      source: 'runtime',
    });

    render(<ProviderRoutesTab />);

    fireEvent.click(await screen.findByRole('button', { name: 'Add provider' }));
    fireEvent.change(screen.getByLabelText('Provider model ID'), {
      target: { value: 'minimax/minimax-m2.5' },
    });
    chooseValue(screen.getByLabelText('OpenRouter routing'), 'sort:throughput');
    fireEvent.click(screen.getByRole('button', { name: 'Verify' }));
    await screen.findByRole('button', { name: 'Verified' });
    expect(createProviderRouteCandidate).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Add' }));

    await waitFor(() => {
      expect(createProviderRouteCandidate).toHaveBeenCalledWith('minimax-fast', {
        route_type: 'on_demand',
        upstream_provider: 'openrouter',
        openrouter_provider: null,
        openrouter_sort: 'throughput',
        base_url: 'https://openrouter.ai/api/v1',
        deployment_type: 'provider_api' as const,
        api_key_id: null,
        provider_model_id: 'minimax/minimax-m2.5',
        quota_limit: null,
        concurrency_limit: null,
        weight: 1,
        capabilities: ROUTE_CAPABILITIES,
      });
    });
  });

  it('filters add-provider choices by route type', async () => {
    const deepinfraRoute = {
      ...route,
      route_id: 'minimax-fast:openrouter[deepinfra]-api',
      route_type: 'on_demand',
      provider: 'openrouter',
      upstream_provider: 'openrouter',
      openrouter_provider: 'deepinfra',
      key_provider: 'openrouter',
      base_url: 'https://openrouter.ai/api/v1',
      deployment_type: 'provider_api' as const,
      provider_model_id: 'minimax/minimax-m2.5',
      endpoint_id: 'minimax-fast:openrouter[deepinfra]-api',
    };
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: [
        {
          provider: 'chutes',
          label: 'Chutes',
          kind: 'chutes',
          key_provider: 'chutes',
          default_base_url: 'https://llm.chutes.ai/v1',
          route_types: ['quota' as const],
        },
        {
          provider: 'deepinfra',
          label: 'DeepInfra via OpenRouter',
          kind: 'openrouter[deepinfra]',
          key_provider: 'openrouter',
          default_base_url: 'https://openrouter.ai/api/v1',
          route_types: ['on_demand' as const, 'concurrency' as const],
        },
        ...providerOptions,
      ],
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route, deepinfraRoute],
    });
    vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'openrouter', keys: [] });

    render(<ProviderRoutesTab />);

    fireEvent.click(await screen.findByRole('button', { name: 'Add provider' }));

    await waitFor(() => {
      expect(listOpenRouterProviderOptions).toHaveBeenCalledWith('minimax/minimax-m2.5');
    });

    const providerSelect = screen.getByLabelText('Provider');
    expect(providerSelect).toHaveAttribute('data-value', 'openrouter');
    expect(
      within(openOptions(providerSelect)).queryByRole('option', { name: 'Chutes' }),
    ).not.toBeInTheDocument();
    expect(
      within(openOptions(providerSelect)).queryByRole('option', { name: 'Featherless' }),
    ).not.toBeInTheDocument();
    expect(
      within(openOptions(providerSelect)).queryByRole('option', { name: 'DeepInfra' }),
    ).not.toBeInTheDocument();
    expect(
      within(openOptions(providerSelect)).getByRole('option', { name: 'OpenRouter' }),
    ).toBeInTheDocument();

    const openRouterSelect = screen.getByLabelText('OpenRouter routing');
    await waitFor(() => {
      expect(
        within(openOptions(openRouterSelect)).queryByRole('option', {
          name: 'Provider: DeepInfra',
        }),
      ).not.toBeInTheDocument();
    });
    expect(
      within(openOptions(openRouterSelect)).getByRole('option', { name: 'Provider: Inceptron' }),
    ).toBeInTheDocument();
    expect(
      within(openOptions(openRouterSelect)).getByRole('option', { name: 'Provider: Chutes' }),
    ).toBeInTheDocument();

    chooseValue(screen.getByLabelText('Route type'), 'quota');

    expect(providerSelect).toHaveAttribute('data-value', 'chutes');
    expect(
      within(openOptions(providerSelect)).getByRole('option', { name: 'Chutes' }),
    ).toBeInTheDocument();
    expect(screen.getByLabelText('Base URL')).toHaveValue('https://llm.chutes.ai/v1');
  });

  it('explains when no quota provider can be added', async () => {
    const quotaRoute = {
      ...route,
      route_id: 'minimax-fast:chutes-api',
      route_type: 'quota',
      provider: 'chutes',
      upstream_provider: 'chutes',
      key_provider: 'chutes',
      base_url: 'https://llm.chutes.ai/v1',
      deployment_type: 'provider_api' as const,
      provider_model_id: 'MiniMaxAI/MiniMax-M2.5-TEE',
      quota_limit: 5000,
      endpoint_id: 'minimax-fast:chutes-api',
    };
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: [
        {
          provider: 'chutes',
          label: 'Chutes',
          kind: 'chutes',
          key_provider: 'chutes',
          default_base_url: 'https://llm.chutes.ai/v1',
          route_types: ['quota' as const],
        },
        ...providerOptions,
      ],
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route, quotaRoute],
    });
    vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'openrouter', keys: [] });

    render(<ProviderRoutesTab />);

    fireEvent.click(await screen.findByRole('button', { name: 'Add provider' }));
    chooseValue(screen.getByLabelText('Route type'), 'quota');

    const providerSelect = screen.getByLabelText('Provider');
    expect(providerSelect).toHaveAttribute('data-value', '');
    // Nothing to choose: the trigger says so instead of offering a fake option.
    expect(providerSelect).toHaveTextContent('No quota providers available');
    expect(
      screen.getByText('This model already has every configured quota provider.'),
    ).toBeInTheDocument();
    expect(screen.getByLabelText('API key')).toHaveAttribute('data-value', '');
    expect(screen.getByLabelText('API key')).toHaveTextContent('No provider selected');
  });

  it('deletes a runtime provider route', async () => {
    const runtimeRoute = {
      ...route,
      route_id: 'minimax-fast:openrouter[parasail]-api',
      route_type: 'on_demand',
      provider: 'openrouter',
      upstream_provider: 'openrouter',
      openrouter_provider: 'parasail',
      key_provider: 'openrouter',
      base_url: 'https://openrouter.ai/api/v1',
      deployment_type: 'provider_api' as const,
      provider_model_id: 'minimax/minimax-m2.5',
      endpoint_id: 'minimax-fast:openrouter[parasail]-api',
      source: 'runtime' as const,
    };
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route, runtimeRoute],
    });
    vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'openrouter', keys: [] });
    vi.mocked(deleteProviderRouteCandidate).mockResolvedValue({
      model_id: 'minimax-fast',
      strategy: 'routewise',
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route],
    });

    render(<ProviderRoutesTab />);

    const row = (
      await screen.findAllByText('minimax-fast:openrouter[parasail]-api', { selector: 'div' })
    )[0].parentElement!.parentElement as HTMLElement;
    fireEvent.click(within(row).getByRole('button', { name: 'Delete' }));

    expect(screen.getByRole('dialog')).toHaveTextContent('This cannot be undone');
    expect(deleteProviderRouteCandidate).not.toHaveBeenCalled();
    confirmAction('Delete');
    await waitFor(() => {
      expect(deleteProviderRouteCandidate).toHaveBeenCalledWith(
        'minimax-fast',
        'minimax-fast:openrouter[parasail]-api',
        undefined,
      );
    });
    await waitFor(() => {
      expect(screen.queryByText('Runtime added')).not.toBeInTheDocument();
    });
  });

  const runtimeOnDemandRoute = {
    ...route,
    route_id: 'minimax-fast:openrouter[parasail]-api',
    route_type: 'on_demand',
    provider: 'openrouter',
    upstream_provider: 'openrouter',
    openrouter_provider: 'parasail',
    key_provider: 'openrouter',
    base_url: 'https://openrouter.ai/api/v1',
    deployment_type: 'provider_api' as const,
    api_key_id: 'key-1',
    api_key: {
      id: 'key-1',
      provider: 'openrouter',
      label: 'staging',
      key_prefix: 'sk-or...1234',
      source: 'db' as const,
    },
    provider_model_id: 'minimax/minimax-m2.5',
    quota_limit: null,
    concurrency_limit: null,
    endpoint_id: 'minimax-fast:openrouter[parasail]-api',
    yaml_weight: 2,
    effective_weight: 2,
    source: 'runtime' as const,
  };

  async function runtimeRow(routeId: string) {
    const [endpoint] = await screen.findAllByText(routeId, { selector: 'div' });
    // Candidate cell -> row grid.
    return endpoint.parentElement!.parentElement as HTMLElement;
  }

  it('edits a runtime route in place through its candidate endpoint', async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route, runtimeOnDemandRoute],
    });
    vi.mocked(listProviderKeys).mockImplementation(async (provider?: string) =>
      providerKeysResponse(provider),
    );
    const moved = {
      ...runtimeOnDemandRoute,
      openrouter_provider: 'deepinfra',
      provider_model_id: 'minimax/minimax-m2.7',
      endpoint_id: 'minimax-fast:openrouter[deepinfra]-api',
      updated_by: '127.0.0.1',
    };
    vi.mocked(updateProviderRouteCandidate).mockResolvedValue(moved);

    render(<ProviderRoutesTab />);

    const row = await runtimeRow('minimax-fast:openrouter[parasail]-api');
    // Runtime rows can be edited as well as deleted.
    expect(within(row).getByRole('button', { name: 'Delete' })).toBeInTheDocument();
    fireEvent.click(within(row).getByRole('button', { name: 'Edit' }));

    const dialog = screen.getByRole('dialog');
    expect(within(dialog).getByLabelText('Provider')).toHaveAttribute('data-value', 'openrouter');
    await waitFor(() => {
      expect(within(dialog).getByLabelText('API key')).toHaveAttribute('data-value', 'key-1');
    });
    chooseValue(within(dialog).getByLabelText('OpenRouter routing'), 'provider:deepinfra');
    fireEvent.change(within(dialog).getByLabelText('Provider model ID'), {
      target: { value: 'minimax/minimax-m2.7' },
    });
    await waitFor(() => {
      expect(listProviderKeys).toHaveBeenCalledWith('openrouter');
    });
    const weightLoads = vi.mocked(listRouteWeights).mock.calls.length;
    fireEvent.click(within(dialog).getByRole('button', { name: /Save changes to/ }));

    await waitFor(() => {
      expect(updateProviderRouteCandidate).toHaveBeenCalledWith(
        'minimax-fast',
        'minimax-fast:openrouter[parasail]-api',
        {
          upstream_provider: 'openrouter',
          openrouter_provider: 'deepinfra',
          openrouter_sort: null,
          base_url: 'https://openrouter.ai/api/v1',
          api_key_id: 'key-1',
          provider_model_id: 'minimax/minimax-m2.7',
          quota_limit: null,
          concurrency_limit: null,
        },
      );
    });
    expect(updateProviderRoute).not.toHaveBeenCalled();
    // The endpoint moved, so the weights keyed by it are read again.
    await waitFor(() => {
      expect(vi.mocked(listRouteWeights).mock.calls.length).toBe(weightLoads + 1);
    });
    expect(await screen.findByText('minimax-fast:openrouter[deepinfra]-api')).toBeInTheDocument();
  });

  it('verifies a runtime route edit and forgets the result when a field changes', async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route, runtimeOnDemandRoute],
    });
    vi.mocked(listProviderKeys).mockImplementation(async (provider?: string) =>
      providerKeysResponse(provider),
    );

    render(<ProviderRoutesTab />);

    const row = await runtimeRow('minimax-fast:openrouter[parasail]-api');
    fireEvent.click(within(row).getByRole('button', { name: 'Edit' }));
    const dialog = screen.getByRole('dialog');
    fireEvent.change(within(dialog).getByLabelText('Provider model ID'), {
      target: { value: 'minimax/minimax-m2.7' },
    });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Verify' }));

    expect(await within(dialog).findByRole('button', { name: 'Verified' })).toHaveClass(
      'bg-emerald-600',
    );
    expect(verifyProviderRoute).toHaveBeenCalledWith(
      'minimax-fast',
      'minimax-fast:openrouter[parasail]-api',
      expect.objectContaining({ provider_model_id: 'minimax/minimax-m2.7' }),
    );
    expect(updateProviderRouteCandidate).not.toHaveBeenCalled();

    fireEvent.change(within(dialog).getByLabelText('Base URL'), {
      target: { value: 'https://openrouter.ai/api/v2' },
    });
    expect(within(dialog).queryByRole('button', { name: 'Verified' })).not.toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Verify' })).toBeInTheDocument();
  });

  it('edits a runtime quota route limit and offers only providers for its type', async () => {
    const runtimeQuotaRoute = {
      ...runtimeOnDemandRoute,
      route_id: 'minimax-fast:featherless-api-quota',
      route_type: 'quota',
      provider: 'featherless',
      upstream_provider: 'featherless',
      openrouter_provider: null,
      key_provider: 'featherless',
      base_url: 'https://api.featherless.ai/v1',
      api_key_id: null,
      api_key: route.api_key,
      provider_model_id: 'MiniMaxAI/MiniMax-M2.5',
      quota_limit: 100,
      endpoint_id: 'minimax-fast:featherless-api-quota',
    };
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: [
        ...providerOptions,
        {
          provider: 'chutes',
          label: 'Chutes',
          kind: 'chutes',
          key_provider: 'chutes',
          default_base_url: 'https://llm.chutes.ai/v1',
          route_types: ['quota' as const],
        },
      ],
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route, runtimeQuotaRoute],
    });
    vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'featherless', keys: [] });
    vi.mocked(updateProviderRouteCandidate).mockResolvedValue({
      ...runtimeQuotaRoute,
      quota_limit: 250,
    });

    render(<ProviderRoutesTab />);

    const row = await runtimeRow('minimax-fast:featherless-api-quota');
    fireEvent.click(within(row).getByRole('button', { name: 'Edit' }));
    const dialog = screen.getByRole('dialog');
    const providerSelect = within(dialog).getByLabelText('Provider');
    const offered = within(openOptions(providerSelect))
      .getAllByRole('option')
      .map((option) => option.getAttribute('data-value'));
    // Only Chutes allows quota here; OpenRouter is left out, and the route's
    // current provider stays selectable so an edit can keep it.
    expect(offered).toEqual(['chutes', 'featherless']);
    // Its own local quota is editable without changing provider.
    fireEvent.change(within(dialog).getByLabelText('Local daily quota'), {
      target: { value: '250' },
    });
    fireEvent.click(within(dialog).getByRole('button', { name: /Save changes to/ }));

    await waitFor(() => {
      expect(updateProviderRouteCandidate).toHaveBeenCalledWith(
        'minimax-fast',
        'minimax-fast:featherless-api-quota',
        expect.objectContaining({ upstream_provider: 'featherless', quota_limit: 250 }),
      );
    });
  });

  it('keeps editing a config route through the override endpoint', async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route, runtimeOnDemandRoute],
    });
    vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'featherless', keys: [] });
    vi.mocked(updateProviderRoute).mockResolvedValue({ ...route, concurrency_limit: 2 });

    render(<ProviderRoutesTab />);

    const row = await runtimeRow('minimax-fast:featherless-api');
    expect(within(row).getByRole('button', { name: 'Delete' })).toBeInTheDocument();
    fireEvent.click(within(row).getByRole('button', { name: 'Edit' }));
    const dialog = screen.getByRole('dialog');
    expect(within(dialog).getByLabelText('Override provider')).toHaveAttribute(
      'data-value',
      'featherless',
    );
    fireEvent.change(within(dialog).getByLabelText('Local concurrency limit'), {
      target: { value: '2' },
    });
    fireEvent.click(within(dialog).getByRole('button', { name: /Save changes to/ }));

    await waitFor(() => {
      expect(updateProviderRoute).toHaveBeenCalledWith(
        'minimax-fast',
        'minimax-fast:featherless-api',
        expect.objectContaining({ concurrency_limit: 2 }),
      );
    });
    expect(updateProviderRouteCandidate).not.toHaveBeenCalled();
  });

  it('keeps the current override provider selectable when it is not a default option', async () => {
    const zaiRoute = {
      ...route,
      upstream_provider: 'zai',
      key_provider: 'zai',
      base_url: 'https://api.z.ai/api/paas/v4',
      deployment_type: 'provider_api' as const,
      provider_model_id: 'glm-4.5',
      source: 'override' as const,
    };
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [zaiRoute],
    });
    vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'zai', keys: [] });

    render(<ProviderRoutesTab />);

    fireEvent.click(await screen.findByRole('button', { name: 'Edit' }));

    expect(screen.getByLabelText('Override provider')).toHaveAttribute('data-value', 'zai');
    expect(
      within(openOptions(screen.getByLabelText('Override provider'))).getByRole('option', {
        name: 'zai',
      }),
    ).toBeInTheDocument();
    await waitFor(() => {
      expect(listProviderKeys).toHaveBeenCalledWith('zai');
    });
  });

  it('updates the selected model routing policy', async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route],
    });
    vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'featherless', keys: [] });
    vi.mocked(updateProviderRouteStrategy).mockResolvedValue({
      model_id: 'minimax-fast',
      strategy: 'fixed',
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [{ ...route, strategy: 'fixed' }],
    });

    render(<ProviderRoutesTab />);

    // Chosen in place: no Edit step, and no save bar until the policy differs.
    const select = await screen.findByLabelText('Routing policy');
    await waitFor(() => expect(select).toHaveAttribute('data-value', 'routewise'));
    expect(select).toHaveTextContent('RouteWise');
    expect(
      screen.queryByRole('button', { name: 'Save changes to minimax-fast routing policy' }),
    ).not.toBeInTheDocument();
    chooseValue(select, 'fixed');
    expect(updateProviderRouteStrategy).not.toHaveBeenCalled();
    fireEvent.click(
      screen.getByRole('button', { name: 'Save changes to minimax-fast routing policy' }),
    );
    expect(screen.queryByRole('dialog')).toBeNull();

    await waitFor(() => {
      expect(updateProviderRouteStrategy).toHaveBeenCalledWith('minimax-fast', 'fixed');
    });
    expect(updateProviderRouteStrategy).toHaveBeenCalledTimes(1);
    await waitFor(() => {
      expect(screen.getByLabelText('Routing policy')).toHaveTextContent('Fixed');
    });
    expect(
      screen.queryByRole('button', { name: 'Save changes to minimax-fast routing policy' }),
    ).not.toBeInTheDocument();
    // The saved policy's controls are shown: weights instead of limits.
    expect(
      screen.getByLabelText('Runtime weight for minimax-fast:featherless-api'),
    ).toBeInTheDocument();
  });

  it('preserves an engine declaration and invalidates verification when deployment changes', async () => {
    const engineRoute = { ...route, deployment_type: 'self_hosted' as const };
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      routes: [engineRoute],
    });
    vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'featherless', keys: [] });
    vi.mocked(verifyProviderRoute).mockResolvedValue({ ok: true });
    vi.mocked(updateProviderRoute).mockResolvedValue({
      ...engineRoute,
      deployment_type: 'provider_api',
    });
    render(<ProviderRoutesTab />);
    fireEvent.click(await screen.findByRole('button', { name: 'Edit' }));
    expect(screen.getByLabelText('Deployment type')).toHaveAttribute('data-value', 'self_hosted');
    fireEvent.click(screen.getByRole('button', { name: 'Verify' }));
    await screen.findByRole('button', { name: 'Verified' });
    // Untouched, the declaration is left to the server, which keeps it.
    const verified = vi.mocked(verifyProviderRoute).mock.calls[0];
    expect(verified.slice(0, 2)).toEqual([route.model_id, route.route_id]);
    expect(verified[2]).toMatchObject({ base_url: route.base_url });
    expect(verified[2]).not.toHaveProperty('deployment_type');
    chooseValue(screen.getByLabelText('Deployment type'), 'provider_api');
    expect(screen.getByRole('button', { name: 'Verify' })).toBeInTheDocument();
    expect(screen.getByLabelText('Base URL')).toHaveValue(route.base_url);
    saveRouteEdit();
    await waitFor(() => {
      expect(updateProviderRoute).toHaveBeenCalledWith(
        route.model_id,
        route.route_id,
        expect.objectContaining({ deployment_type: 'provider_api', base_url: route.base_url }),
      );
    });
  });

  it('does not carry an engine declaration to a new base URL', async () => {
    const engineRoute = { ...route, deployment_type: 'self_hosted' as const };
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      routes: [engineRoute],
    });
    vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'featherless', keys: [] });
    vi.mocked(verifyProviderRoute).mockResolvedValue({ ok: true });
    vi.mocked(updateProviderRoute).mockResolvedValue({
      ...engineRoute,
      deployment_type: 'provider_api',
    });
    render(<ProviderRoutesTab />);
    fireEvent.click(await screen.findByRole('button', { name: 'Edit' }));
    const deploymentSelect = screen.getByLabelText('Deployment type');
    const options = within(openOptions(deploymentSelect));
    expect(options.queryByRole('option', { name: /Auto/i })).not.toBeInTheDocument();
    expect(options.getByRole('option', { name: 'Self-hosted engine' })).toBeInTheDocument();
    expect(options.getByRole('option', { name: 'Provider API' })).toBeInTheDocument();
    fireEvent.keyDown(deploymentSelect, { key: 'Escape' });

    chooseValue(deploymentSelect, 'self_hosted');
    fireEvent.change(screen.getByLabelText('Base URL'), {
      target: { value: 'https://api.featherless.ai/v2' },
    });
    expect(deploymentSelect).toHaveAttribute('data-value', 'provider_api');
    fireEvent.change(screen.getByLabelText('Base URL'), {
      target: { value: 'http://localhost:18800/v1' },
    });
    expect(deploymentSelect).toHaveAttribute('data-value', 'self_hosted');
    fireEvent.change(screen.getByLabelText('Base URL'), {
      target: { value: 'https://API.featherless.ai/v1/' },
    });
    // Back on the route's own endpoint, its declaration shows again.
    expect(deploymentSelect).toHaveAttribute('data-value', 'self_hosted');
    fireEvent.change(screen.getByLabelText('Base URL'), {
      target: { value: 'https://api.featherless.ai/v2' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Verify' }));
    await screen.findByRole('button', { name: 'Verified' });
    saveRouteEdit();
    await waitFor(() => expect(updateProviderRoute).toHaveBeenCalled());
    const payload = vi.mocked(updateProviderRoute).mock.calls[0][2];
    expect(payload).toMatchObject({ base_url: 'https://api.featherless.ai/v2' });
    expect(payload).not.toHaveProperty('deployment_type');
  });

  it('keeps a pinned OpenRouter declaration only while the pin is unchanged', async () => {
    const openRouterRoute = {
      ...route,
      route_id: 'minimax-fast:openrouter[parasail]-api',
      route_type: 'on_demand',
      provider: 'openrouter',
      upstream_provider: 'openrouter',
      openrouter_provider: 'parasail',
      key_provider: 'openrouter',
      base_url: 'https://openrouter.ai/api/v1',
      deployment_type: 'self_hosted' as const,
      provider_model_id: 'minimax/minimax-m2.5',
      endpoint_id: 'minimax-fast:openrouter[parasail]-api',
    };
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [openRouterRoute],
    });
    vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'openrouter', keys: [] });
    render(<ProviderRoutesTab />);
    fireEvent.click(await screen.findByRole('button', { name: 'Edit' }));
    expect(screen.getByLabelText('Deployment type')).toHaveAttribute('data-value', 'self_hosted');
    // Another pin is another endpoint; deployment infers explicitly from the host.
    chooseValue(screen.getByLabelText('OpenRouter routing'), 'provider:deepinfra');
    expect(screen.getByLabelText('Deployment type')).toHaveAttribute('data-value', 'provider_api');
    chooseValue(screen.getByLabelText('OpenRouter routing'), 'provider:parasail');
    expect(screen.getByLabelText('Deployment type')).toHaveAttribute('data-value', 'self_hosted');
  });

  it('infers explicit deployment type from base URL in Add provider until manually overridden', async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      routes: [route],
    });
    vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'featherless', keys: [] });
    render(<ProviderRoutesTab />);
    fireEvent.click(await screen.findByRole('button', { name: 'Add provider' }));
    const dialog = screen.getByRole('dialog');
    const deploymentSelect = within(dialog).getByLabelText('Deployment type');
    expect(deploymentSelect).toHaveAttribute('data-value', 'provider_api');

    fireEvent.change(within(dialog).getByLabelText('Base URL'), {
      target: { value: 'http://localhost:8000/v1' },
    });
    expect(deploymentSelect).toHaveAttribute('data-value', 'self_hosted');

    fireEvent.change(within(dialog).getByLabelText('Base URL'), {
      target: { value: 'https://api.example.com/v1' },
    });
    expect(deploymentSelect).toHaveAttribute('data-value', 'provider_api');

    // Manual selection sticks even if the admin later edits the URL.
    chooseValue(deploymentSelect, 'self_hosted');
    fireEvent.change(within(dialog).getByLabelText('Base URL'), {
      target: { value: 'https://lan-cluster.internal/v1' },
    });
    expect(deploymentSelect).toHaveAttribute('data-value', 'self_hosted');
  });

  it('flags a saved override that is not in effect', async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      routes: [{ ...route, source: 'override', override_applied: false }],
    });
    render(<ProviderRoutesTab />);
    expect(await screen.findByText('Override not applied')).toBeInTheDocument();
    expect(screen.queryByText('Override active')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Reset config' })).toBeInTheDocument();
  });
  describe('writes', () => {
    const fixedRoute = { ...route, strategy: 'fixed', route_type: 'on_demand' };
    const secondFixedRoute = {
      ...fixedRoute,
      route_id: 'minimax-fast:openrouter-api',
      provider: 'openrouter',
      upstream_provider: 'openrouter',
      key_provider: 'openrouter',
      base_url: 'https://openrouter.ai/api/v1',
      endpoint_id: 'minimax-fast:openrouter-api',
    };
    const weightFor = (endpointId: string, weight: number) => ({
      model_id: 'minimax-fast',
      strategy: 'fixed',
      endpoint_id: endpointId,
      provider: 'featherless',
      base_url: 'https://api.featherless.ai/v1',
      yaml_weight: 1,
      override_weight: weight === 1 ? null : weight,
      effective_weight: weight,
    });

    function renderRoutewiseRoute(routes: unknown[] = [route]) {
      vi.mocked(listProviderRoutes).mockResolvedValue({
        provider_options: providerOptions,
        openrouter_provider_options: openRouterProviderOptions,
        routes: routes as never,
      });
      vi.mocked(listProviderKeys).mockImplementation(async (provider?: string) =>
        providerKeysResponse(provider),
      );
      render(<ProviderRoutesTab />);
    }

    const writes = () => [
      updateProviderRoute,
      updateProviderRouteStrategy,
      updateProviderRouteCandidate,
      updateProviderRouteCapabilities,
      resetProviderRouteCapabilities,
      setRouteWeight,
      clearRouteWeight,
      createProviderRouteCandidate,
      createProviderRouteModel,
      deleteProviderRoute,
      deleteProviderRouteCandidate,
    ];

    it('never writes from browsing or reselecting a select, and holds the model while a policy change is unsaved', async () => {
      const otherRoute = {
        ...route,
        model_id: 'other-model',
        route_id: 'other-model:featherless-api',
        endpoint_id: 'other-model:featherless-api',
      };
      renderRoutewiseRoute([route, otherRoute]);
      const policy = await screen.findByLabelText('Routing policy');
      await waitFor(() => expect(policy).toHaveAttribute('data-value', 'routewise'));
      const selector = screen.getByLabelText('Selected model');
      const createModel = screen.getByRole('button', { name: 'Create model' });

      // The searchable model list: browsing, dismissing and choosing the same model.
      fireEvent.keyDown(selector, { key: 'ArrowDown' });
      fireEvent.keyDown(selector, { key: 'ArrowDown' });
      fireEvent.keyDown(selector, { key: 'Escape' });
      chooseValue(selector, 'minimax-fast');
      expect(selector).toHaveAttribute('data-value', 'minimax-fast');

      // Browsing the policy, or choosing the saved one, is no change and holds nothing.
      fireEvent.keyDown(policy, { key: 'ArrowDown' });
      fireEvent.keyDown(policy, { key: 'Escape' });
      chooseValue(policy, 'routewise');
      expect(
        screen.queryByRole('button', { name: 'Save changes to minimax-fast routing policy' }),
      ).not.toBeInTheDocument();
      expect(selector).toBeEnabled();
      expect(createModel).toBeEnabled();
      // A different policy is only a draft, and it holds the model.
      chooseValue(policy, 'fixed');
      expect(screen.getByText('1 unsaved change')).toBeVisible();
      expect(selector).toBeDisabled();
      expect(createModel).toBeDisabled();
      expect(selector).toHaveAttribute('title', 'Save or discard the unsaved changes first');

      // Discard drops it and releases the model, which can then be switched.
      fireEvent.click(
        screen.getByRole('button', { name: 'Discard changes to minimax-fast routing policy' }),
      );
      expect(screen.getByLabelText('Routing policy')).toHaveTextContent('RouteWise');
      expect(selector).toBeEnabled();
      expect(createModel).toBeEnabled();
      chooseValue(selector, 'other-model');
      expect(selector).toHaveAttribute('data-value', 'other-model');
      expect(screen.getByLabelText('Routing policy')).toBeEnabled();
      expect(
        screen.queryByRole('button', { name: 'Save changes to other-model routing policy' }),
      ).not.toBeInTheDocument();

      // The route editor's selects: the same provider again is no change.
      fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
      const provider = screen.getByLabelText('Override provider');
      fireEvent.keyDown(provider, { key: 'ArrowDown' });
      fireEvent.keyDown(provider, { key: 'Escape' });
      chooseValue(provider, 'featherless');
      expect(screen.getByText('No changes yet')).toBeVisible();
      expect(
        screen.getByRole('button', { name: 'Save changes to other-model / featherless' }),
      ).toBeDisabled();

      for (const write of writes()) expect(write).not.toHaveBeenCalled();
    });

    it('holds the model selection while a fixed weight is unsaved, and Discard releases it', async () => {
      const otherRoute = {
        ...fixedRoute,
        model_id: 'other-model',
        route_id: 'other-model:featherless-api',
        endpoint_id: 'other-model:featherless-api',
      };
      vi.mocked(listProviderRoutes).mockResolvedValue({
        provider_options: providerOptions,
        openrouter_provider_options: openRouterProviderOptions,
        routes: [fixedRoute, otherRoute],
      });
      render(<ProviderRoutesTab />);

      const weight = await screen.findByLabelText(`Runtime weight for ${fixedRoute.endpoint_id}`);
      const selector = screen.getByLabelText('Selected model');
      const createModel = screen.getByRole('button', { name: 'Create model' });
      // The saved weight typed again is no change, and holds nothing.
      fireEvent.change(weight, { target: { value: '1' } });
      expect(selector).toBeEnabled();
      expect(createModel).toBeEnabled();

      fireEvent.change(weight, { target: { value: '3' } });
      expect(selector).toBeDisabled();
      expect(createModel).toBeDisabled();

      fireEvent.click(
        screen.getByRole('button', { name: 'Discard changes to minimax-fast weights' }),
      );
      expect(selector).toBeEnabled();
      chooseValue(selector, 'other-model');
      expect(
        await screen.findByLabelText(`Runtime weight for ${otherRoute.endpoint_id}`),
      ).toHaveValue(1);
      expect(setRouteWeight).not.toHaveBeenCalled();
    });

    it('keeps Save disabled for an unchanged route, and Cancel closes it with zero writes', async () => {
      renderRoutewiseRoute();

      fireEvent.click(await screen.findByRole('button', { name: 'Edit' }));
      expect(screen.getByText('No changes yet')).toBeVisible();
      expect(
        screen.getByRole('button', { name: 'Save changes to minimax-fast / featherless' }),
      ).toBeDisabled();

      fireEvent.change(screen.getByLabelText('Provider model ID'), {
        target: { value: 'something-else' },
      });
      // Typed back to the saved value, it is no change.
      fireEvent.change(screen.getByLabelText('Provider model ID'), {
        target: { value: 'MiniMaxAI/MiniMax-M2.5' },
      });
      expect(
        screen.getByRole('button', { name: 'Save changes to minimax-fast / featherless' }),
      ).toBeDisabled();

      fireEvent.change(screen.getByLabelText('Provider model ID'), {
        target: { value: 'something-else' },
      });
      fireEvent.click(
        screen.getByRole('button', { name: 'Cancel editing minimax-fast / featherless' }),
      );
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
      expect(updateProviderRoute).not.toHaveBeenCalled();

      fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
      expect(screen.getByLabelText('Provider model ID')).toHaveValue('MiniMaxAI/MiniMax-M2.5');
    });

    it('refuses a zero concurrency limit before any write', async () => {
      renderRoutewiseRoute();

      fireEvent.click(await screen.findByRole('button', { name: 'Edit' }));
      fireEvent.change(screen.getByLabelText('Local concurrency limit'), {
        target: { value: '0' },
      });
      saveRouteEdit();

      // The browser's own check (min 1) stops the submit, so nothing is written.
      expect(screen.getByLabelText('Local concurrency limit')).toBeInvalid();
      expect(screen.getAllByRole('dialog')).toHaveLength(1);
      expect(verifyProviderRoute).not.toHaveBeenCalled();
      expect(updateProviderRoute).not.toHaveBeenCalled();
    });

    it('keeps the editor and its drafts when a route save fails, and saves again once', async () => {
      vi.mocked(updateProviderRoute)
        .mockRejectedValueOnce(new Error('upstream refused the target'))
        .mockResolvedValueOnce({ ...route, provider_model_id: 'minimax/minimax-m2.5' });
      renderRoutewiseRoute();

      fireEvent.click(await screen.findByRole('button', { name: 'Edit' }));
      fireEvent.change(screen.getByLabelText('Provider model ID'), {
        target: { value: 'minimax/minimax-m2.5' },
      });
      saveRouteEdit();

      const editor = screen.getByRole('dialog', { name: 'Edit provider route' });
      expect(await within(editor).findByRole('alert')).toHaveTextContent(
        'upstream refused the target',
      );
      expect(screen.getByLabelText('Provider model ID')).toHaveValue('minimax/minimax-m2.5');
      expect(screen.getByText('1 unsaved change')).toBeVisible();
      expect(updateProviderRoute).toHaveBeenCalledTimes(1);

      saveRouteEdit();
      await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
      expect(updateProviderRoute).toHaveBeenCalledTimes(2);
    });

    it('holds a second Save, closing and the fields while a route save is in flight', async () => {
      let finish!: (value: typeof route) => void;
      vi.mocked(updateProviderRoute).mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            finish = resolve as (value: typeof route) => void;
          }),
      );
      renderRoutewiseRoute();

      fireEvent.click(await screen.findByRole('button', { name: 'Edit' }));
      fireEvent.change(screen.getByLabelText('Provider model ID'), {
        target: { value: 'minimax/minimax-m2.5' },
      });
      saveRouteEdit();

      const editor = screen.getByRole('dialog', { name: 'Edit provider route' });
      const saving = within(editor).getByRole('button', {
        name: 'Save changes to minimax-fast / featherless',
      });
      expect(saving).toHaveTextContent('Saving…');
      expect(saving).toBeDisabled();
      expect(
        within(editor).getByRole('button', { name: 'Cancel editing minimax-fast / featherless' }),
      ).toBeDisabled();
      expect(within(editor).getByRole('button', { name: 'Close' })).toBeDisabled();
      // What is being saved stays what the form shows: an edit made now would be lost.
      expect(within(editor).getByLabelText('Provider model ID')).toBeDisabled();
      expect(within(editor).getByLabelText('Base URL')).toBeDisabled();
      expect(within(editor).getByLabelText('Deployment type')).toBeDisabled();
      fireEvent.click(saving);
      fireEvent.submit(saving.closest('form') as HTMLFormElement);
      expect(screen.getAllByRole('dialog')).toHaveLength(1);
      expect(updateProviderRoute).toHaveBeenCalledTimes(1);

      finish({ ...route, provider_model_id: 'minimax/minimax-m2.5' });
      await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
      expect(updateProviderRoute).toHaveBeenCalledTimes(1);
    });

    it('adds a new route once on Add, with the capabilities it declares, and no review', async () => {
      renderRoutewiseRoute();
      vi.mocked(createProviderRouteCandidate).mockResolvedValue({
        ...route,
        route_id: 'minimax-fast:openrouter-api',
        route_type: 'on_demand',
        provider: 'openrouter',
        upstream_provider: 'openrouter',
        key_provider: 'openrouter',
        base_url: 'https://openrouter.ai/api/v1',
        provider_model_id: 'minimax/minimax-m2.5',
        endpoint_id: 'minimax-fast:openrouter-api',
        source: 'runtime',
      });

      fireEvent.click(await screen.findByRole('button', { name: 'Add provider' }));
      fireEvent.change(screen.getByLabelText('Provider model ID'), {
        target: { value: 'minimax/minimax-m2.5' },
      });
      chooseValue(screen.getByLabelText('OpenRouter routing'), 'sort:throughput');
      expect(createProviderRouteCandidate).not.toHaveBeenCalled();
      fireEvent.click(screen.getByRole('button', { name: 'Add' }));

      // Only the form: Add writes the route, with nothing stacked over it.
      expect(screen.getAllByRole('dialog')).toHaveLength(1);
      await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
      expect(createProviderRouteCandidate).toHaveBeenCalledTimes(1);
      // The added route declares its own capabilities, started from the first route's.
      expect(createProviderRouteCandidate).toHaveBeenCalledWith(
        'minimax-fast',
        expect.objectContaining({
          route_type: 'on_demand',
          upstream_provider: 'openrouter',
          base_url: 'https://openrouter.ai/api/v1',
          provider_model_id: 'minimax/minimax-m2.5',
          openrouter_sort: 'throughput',
          capabilities: ROUTE_CAPABILITIES,
        }),
      );
      expect(await screen.findByText('Runtime added')).toBeInTheDocument();
    });

    it('keeps the create form and its values when a create fails, and creates once on a retry', async () => {
      vi.mocked(createProviderRouteModel)
        .mockRejectedValueOnce(new Error('Model already exists'))
        .mockResolvedValueOnce({
          ...route,
          model_id: 'deepseek-v4-flash',
          strategy: 'fixed',
          route_id: 'deepseek-v4-flash:openrouter-api',
          route_type: 'on_demand',
          provider: 'openrouter',
          upstream_provider: 'openrouter',
          key_provider: 'openrouter',
          base_url: 'https://openrouter.ai/api/v1',
          provider_model_id: 'deepseek/deepseek-v4-flash',
          endpoint_id: 'deepseek-v4-flash:openrouter-api',
          source: 'runtime',
        });
      renderRoutewiseRoute();

      fireEvent.click(await screen.findByRole('button', { name: 'Create model' }));
      fireEvent.change(screen.getByLabelText('Model ID'), {
        target: { value: 'deepseek-v4-flash' },
      });
      fireEvent.change(screen.getByLabelText('Provider model ID'), {
        target: { value: 'deepseek/deepseek-v4-flash' },
      });
      fillRuntimeModelPricing();
      fillRuntimeModelCapabilities();
      expect(createProviderRouteModel).not.toHaveBeenCalled();
      fireEvent.click(screen.getByRole('button', { name: 'Create' }));

      const form = screen.getByRole('dialog', { name: 'Create model' });
      expect(await within(form).findByRole('alert')).toHaveTextContent('Model already exists');
      expect(createProviderRouteModel).toHaveBeenCalledTimes(1);
      expect(createProviderRouteModel).toHaveBeenCalledWith(
        expect.objectContaining({
          model_id: 'deepseek-v4-flash',
          required_role: 'admin',
          // A USD runtime sends its native prices with their currency: the
          // backend derives the legacy USD tariff itself.
          currency: 'USD',
          prices: { prompt: '0.14', completion: '0.28' },
          capabilities: RUNTIME_MODEL_CAPABILITIES,
        }),
      );
      // The native amount is sent once, never both native and legacy fields.
      expect(vi.mocked(createProviderRouteModel).mock.calls[0][0]).not.toHaveProperty('pricing');
      expect(screen.getByLabelText('Model ID')).toHaveValue('deepseek-v4-flash');
      expect(screen.getByLabelText('Provider model ID')).toHaveValue('deepseek/deepseek-v4-flash');

      fireEvent.click(screen.getByRole('button', { name: 'Create' }));
      await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
      expect(createProviderRouteModel).toHaveBeenCalledTimes(2);
      expect(await screen.findByText('deepseek-v4-flash')).toBeInTheDocument();
    });

    it('holds the add form, its fields and closing while the route is being added', async () => {
      let finish!: (value: Awaited<ReturnType<typeof createProviderRouteCandidate>>) => void;
      vi.mocked(createProviderRouteCandidate).mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            finish = resolve;
          }),
      );
      renderRoutewiseRoute();

      fireEvent.click(await screen.findByRole('button', { name: 'Add provider' }));
      fireEvent.change(screen.getByLabelText('Provider model ID'), {
        target: { value: 'minimax/minimax-m2.5' },
      });
      fireEvent.click(screen.getByRole('button', { name: 'Add' }));

      const form = screen.getByRole('dialog', { name: 'Add provider route' });
      const adding = within(form).getByRole('button', { name: 'Adding…' });
      expect(adding).toBeDisabled();
      expect(within(form).getByRole('button', { name: 'Close' })).toBeDisabled();
      // A field changed now would not be what is added, and the form closes on success.
      expect(within(form).getByLabelText('Provider model ID')).toBeDisabled();
      expect(within(form).getByLabelText('Base URL')).toBeDisabled();
      expect(within(form).getByLabelText('Context length (tokens)')).toBeDisabled();
      fireEvent.submit(adding.closest('form') as HTMLFormElement);
      expect(createProviderRouteCandidate).toHaveBeenCalledTimes(1);

      finish({ ...route, route_id: 'minimax-fast:openrouter-api', source: 'runtime' });
      await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
      expect(createProviderRouteCandidate).toHaveBeenCalledTimes(1);
    });

    it('starts a reopened create form without the last failure', async () => {
      vi.mocked(createProviderRouteCandidate).mockRejectedValueOnce(new Error('route exists'));
      renderRoutewiseRoute();

      fireEvent.click(await screen.findByRole('button', { name: 'Add provider' }));
      fireEvent.change(screen.getByLabelText('Provider model ID'), {
        target: { value: 'minimax/minimax-m2.5' },
      });
      fireEvent.click(screen.getByRole('button', { name: 'Add' }));
      const form = screen.getByRole('dialog', { name: 'Add provider route' });
      expect(await within(form).findByRole('alert')).toHaveTextContent('route exists');

      fireEvent.click(within(form).getByRole('button', { name: 'Close' }));
      fireEvent.click(screen.getByRole('button', { name: 'Add provider' }));
      expect(
        within(screen.getByRole('dialog', { name: 'Add provider route' })).queryByRole('alert'),
      ).toBeNull();
      expect(createProviderRouteCandidate).toHaveBeenCalledTimes(1);
    });

    it('discards weight drafts with zero writes', async () => {
      vi.mocked(listProviderRoutes).mockResolvedValue({
        provider_options: providerOptions,
        openrouter_provider_options: openRouterProviderOptions,
        routes: [fixedRoute],
      });

      render(<ProviderRoutesTab />);

      const weight = await screen.findByLabelText(
        'Runtime weight for minimax-fast:featherless-api',
      );
      fireEvent.change(weight, { target: { value: '5' } });
      expect(screen.getByText('1 unsaved change')).toBeVisible();
      fireEvent.click(
        screen.getByRole('button', { name: 'Discard changes to minimax-fast weights' }),
      );

      expect(weight).toHaveValue(1);
      expect(screen.queryByText('1 unsaved change')).not.toBeInTheDocument();
      expect(setRouteWeight).not.toHaveBeenCalled();
    });

    it('refuses a negative weight before any write', async () => {
      vi.mocked(listProviderRoutes).mockResolvedValue({
        provider_options: providerOptions,
        openrouter_provider_options: openRouterProviderOptions,
        routes: [fixedRoute],
      });

      render(<ProviderRoutesTab />);

      fireEvent.change(
        await screen.findByLabelText('Runtime weight for minimax-fast:featherless-api'),
        { target: { value: '-1' } },
      );
      fireEvent.click(screen.getByRole('button', { name: 'Save changes to minimax-fast weights' }));

      expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
      expect(screen.getByText('Weight must be a non-negative number.')).toBeVisible();
      expect(setRouteWeight).not.toHaveBeenCalled();
    });

    it('reports a partial weight save and retries only the unsaved weight', async () => {
      vi.mocked(listProviderRoutes).mockResolvedValue({
        provider_options: providerOptions,
        openrouter_provider_options: openRouterProviderOptions,
        routes: [fixedRoute, secondFixedRoute],
      });
      vi.mocked(listRouteWeights).mockResolvedValue([
        weightFor(fixedRoute.endpoint_id, 1),
        weightFor(secondFixedRoute.endpoint_id, 1),
      ]);
      vi.mocked(setRouteWeight)
        .mockResolvedValueOnce(weightFor(fixedRoute.endpoint_id, 2))
        .mockRejectedValueOnce(new Error('write failed'))
        .mockResolvedValueOnce(weightFor(secondFixedRoute.endpoint_id, 4));

      render(<ProviderRoutesTab />);

      fireEvent.change(
        await screen.findByLabelText(`Runtime weight for ${fixedRoute.endpoint_id}`),
        { target: { value: '2' } },
      );
      fireEvent.change(
        screen.getByLabelText(`Runtime weight for ${secondFixedRoute.endpoint_id}`),
        { target: { value: '4' } },
      );
      expect(screen.getByText('2 unsaved changes')).toBeVisible();
      fireEvent.click(screen.getByRole('button', { name: 'Save changes to minimax-fast weights' }));

      expect(
        await screen.findByText(/minimax-fast:openrouter-api could not be saved: write failed/),
      ).toHaveTextContent('1 change was saved; the rest are still unsaved.');
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
      expect(screen.getByText('1 unsaved change')).toBeVisible();
      expect(screen.getByLabelText(`Runtime weight for ${fixedRoute.endpoint_id}`)).toHaveValue(2);
      expect(
        screen.getByLabelText(`Runtime weight for ${secondFixedRoute.endpoint_id}`),
      ).toHaveValue(4);

      // Saving again sends only the weight still unsaved.
      fireEvent.click(screen.getByRole('button', { name: 'Save changes to minimax-fast weights' }));
      await waitFor(() =>
        expect(
          screen.queryByRole('button', { name: 'Save changes to minimax-fast weights' }),
        ).not.toBeInTheDocument(),
      );
      expect(vi.mocked(setRouteWeight).mock.calls).toEqual([
        ['minimax-fast', fixedRoute.endpoint_id, 2],
        ['minimax-fast', secondFixedRoute.endpoint_id, 4],
        ['minimax-fast', secondFixedRoute.endpoint_id, 4],
      ]);
    });

    it('discards a routing policy draft with zero writes', async () => {
      renderRoutewiseRoute();

      const policy = await screen.findByLabelText('Routing policy');
      await waitFor(() => expect(policy).toHaveAttribute('data-value', 'routewise'));
      chooseValue(policy, 'fixed');
      expect(policy).toHaveTextContent('Fixed');
      fireEvent.click(
        screen.getByRole('button', { name: 'Discard changes to minimax-fast routing policy' }),
      );

      expect(policy).toHaveTextContent('RouteWise');
      expect(
        screen.queryByRole('button', { name: 'Save changes to minimax-fast routing policy' }),
      ).not.toBeInTheDocument();
      expect(updateProviderRouteStrategy).not.toHaveBeenCalled();
    });

    it('refuses an invalid concurrency limit before any write', async () => {
      const runtimeRoute = {
        ...route,
        route_id: 'minimax-fast:openrouter[parasail]-api',
        provider: 'openrouter',
        upstream_provider: 'openrouter',
        openrouter_provider: 'parasail',
        key_provider: 'openrouter',
        base_url: 'https://openrouter.ai/api/v1',
        concurrency_limit: 2,
        endpoint_id: 'minimax-fast:openrouter[parasail]-api',
        source: 'runtime' as const,
      };
      renderRoutewiseRoute([route, runtimeRoute]);

      fireEvent.change(
        await screen.findByLabelText('Concurrency limit for minimax-fast:openrouter[parasail]-api'),
        { target: { value: '0' } },
      );
      fireEvent.click(
        screen.getByRole('button', {
          name: 'Save changes to minimax-fast:openrouter[parasail]-api concurrency limit',
        }),
      );

      expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
      expect(screen.getByText('Concurrency limit must be a positive integer.')).toBeVisible();
      expect(updateProviderRouteCandidate).not.toHaveBeenCalled();
    });

    it("saves and discards each row's concurrency limit on its own", async () => {
      const openRouterRoute = (provider: string, limit: number) => ({
        ...route,
        route_id: `minimax-fast:openrouter[${provider}]-api`,
        provider: 'openrouter',
        upstream_provider: 'openrouter',
        openrouter_provider: provider,
        key_provider: 'openrouter',
        base_url: 'https://openrouter.ai/api/v1',
        concurrency_limit: limit,
        endpoint_id: `minimax-fast:openrouter[${provider}]-api`,
        source: 'runtime' as const,
      });
      const parasail = openRouterRoute('parasail', 2);
      const deepinfra = openRouterRoute('deepinfra', 3);
      let finishSave!: () => void;
      vi.mocked(updateProviderRouteCandidate).mockImplementation(
        () =>
          new Promise((resolve) => {
            finishSave = () => resolve({ ...parasail, concurrency_limit: 4 });
          }),
      );
      renderRoutewiseRoute([route, parasail, deepinfra]);

      const parasailLimit = await screen.findByLabelText(
        `Concurrency limit for ${parasail.endpoint_id}`,
      );
      const deepinfraLimit = screen.getByLabelText(
        `Concurrency limit for ${deepinfra.endpoint_id}`,
      );
      const selector = screen.getByLabelText('Selected model');
      const policy = screen.getByLabelText('Routing policy');
      fireEvent.change(parasailLimit, { target: { value: '4' } });
      fireEvent.change(deepinfraLimit, { target: { value: '6' } });
      // Switching model or policy would drop them, or hide them behind weights.
      expect(selector).toBeDisabled();
      expect(policy).toBeDisabled();

      fireEvent.click(
        screen.getByRole('button', {
          name: `Save changes to ${parasail.endpoint_id} concurrency limit`,
        }),
      );
      expect(screen.queryByRole('dialog')).toBeNull();
      // Only the row being saved reads as saving; the other row's bar is not its write.
      expect(
        screen.getByRole('button', {
          name: `Save changes to ${parasail.endpoint_id} concurrency limit`,
        }),
      ).toHaveTextContent('Saving…');
      expect(
        screen.getByRole('button', {
          name: `Save changes to ${deepinfra.endpoint_id} concurrency limit`,
        }),
      ).toHaveTextContent('Save changes');
      // A write is running, so the model stays held whatever the drafts.
      expect(selector).toBeDisabled();
      finishSave();
      await waitFor(() =>
        expect(
          screen.queryByRole('button', {
            name: `Save changes to ${parasail.endpoint_id} concurrency limit`,
          }),
        ).not.toBeInTheDocument(),
      );
      expect(vi.mocked(updateProviderRouteCandidate).mock.calls).toEqual([
        ['minimax-fast', parasail.route_id, { concurrency_limit: 4 }],
      ]);

      // The other row keeps its draft, and the model stays held for it.
      expect(deepinfraLimit).toHaveValue(6);
      expect(selector).toBeDisabled();
      fireEvent.click(
        screen.getByRole('button', {
          name: `Discard changes to ${deepinfra.endpoint_id} concurrency limit`,
        }),
      );
      expect(deepinfraLimit).toHaveValue(3);
      expect(parasailLimit).toHaveValue(4);
      expect(selector).toBeEnabled();
      expect(policy).toBeEnabled();
      expect(updateProviderRouteCandidate).toHaveBeenCalledTimes(1);
    });

    it('lets a refreshed limit show through a draft typed back to the saved one', async () => {
      const openRouterRoute = (provider: string, limit: number) => ({
        ...route,
        route_id: `minimax-fast:openrouter[${provider}]-api`,
        provider: 'openrouter',
        upstream_provider: 'openrouter',
        openrouter_provider: provider,
        key_provider: 'openrouter',
        base_url: 'https://openrouter.ai/api/v1',
        concurrency_limit: limit,
        endpoint_id: `minimax-fast:openrouter[${provider}]-api`,
        source: 'runtime' as const,
      });
      const parasail = openRouterRoute('parasail', 2);
      const deepinfra = openRouterRoute('deepinfra', 3);
      // Deleting a route answers with the model's routes as they now stand:
      // parasail's limit was changed meanwhile.
      vi.mocked(deleteProviderRouteCandidate).mockResolvedValue({
        model_id: 'minimax-fast',
        strategy: 'routewise',
        provider_options: providerOptions,
        openrouter_provider_options: openRouterProviderOptions,
        routes: [route, { ...parasail, concurrency_limit: 5 }] as never,
      });
      renderRoutewiseRoute([route, parasail, deepinfra]);

      const parasailLimit = await screen.findByLabelText(
        `Concurrency limit for ${parasail.endpoint_id}`,
      );
      fireEvent.change(parasailLimit, { target: { value: '4' } });
      fireEvent.change(parasailLimit, { target: { value: '2' } });
      expect(screen.queryByText('1 unsaved change')).not.toBeInTheDocument();

      const row = screen.getAllByText(deepinfra.endpoint_id, { selector: 'div' })[0].parentElement!
        .parentElement as HTMLElement;
      fireEvent.click(within(row).getByRole('button', { name: 'Delete' }));
      confirmAction('Delete');
      await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());

      // No stale copy of 2 is left to mask the new limit or to come back as a change.
      expect(screen.getByLabelText(`Concurrency limit for ${parasail.endpoint_id}`)).toHaveValue(5);
      expect(screen.queryByText('1 unsaved change')).not.toBeInTheDocument();
      expect(updateProviderRouteCandidate).not.toHaveBeenCalled();
    });

    it('keeps a failed row action in its dialog, and Cancel writes nothing', async () => {
      const runtimeRoute = { ...route, source: 'runtime' as const };
      vi.mocked(deleteProviderRouteCandidate).mockRejectedValue(new Error('route is in use'));
      renderRoutewiseRoute([runtimeRoute]);

      fireEvent.click(await screen.findByRole('button', { name: 'Delete' }));
      const confirm = screen.getByRole('dialog', {
        name: 'Delete runtime route minimax-fast:featherless-api?',
      });
      expect(within(confirm).getByRole('button', { name: 'Cancel' })).toHaveFocus();
      confirmAction('Delete');

      expect(await within(confirm).findByRole('alert')).toHaveTextContent('route is in use');
      expect(deleteProviderRouteCandidate).toHaveBeenCalledTimes(1);
      fireEvent.click(within(confirm).getByRole('button', { name: 'Cancel' }));
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
      expect(deleteProviderRouteCandidate).toHaveBeenCalledTimes(1);
    });

    it('disables a route on its click, holding the row actions until the write ends', async () => {
      let finish!: (value: typeof route) => void;
      vi.mocked(updateProviderRouteState).mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            finish = resolve as (value: typeof route) => void;
          }),
      );
      renderRoutewiseRoute();

      fireEvent.click(await screen.findByRole('button', { name: 'Disable' }));
      expect(screen.queryByRole('dialog')).toBeNull();
      expect(updateProviderRouteState).toHaveBeenCalledWith('minimax-fast', route.route_id, {
        disabled: true,
      });
      const disabling = screen.getByRole('button', { name: 'Disabling...' });
      expect(disabling).toBeDisabled();
      expect(screen.getByRole('button', { name: 'Delete' })).toBeDisabled();
      expect(screen.getByLabelText('Selected model')).toBeDisabled();
      // No editor opens meanwhile: its save would wait for this write, and read "Saving…".
      expect(screen.getByRole('button', { name: 'Edit' })).toBeDisabled();
      expect(screen.getByRole('button', { name: 'Add provider' })).toBeDisabled();
      fireEvent.click(disabling);
      expect(updateProviderRouteState).toHaveBeenCalledTimes(1);

      finish({ ...route, disabled: true } as typeof route);
      expect(await screen.findByRole('button', { name: 'Enable' })).toBeEnabled();
      expect(screen.getByLabelText('Selected model')).toBeEnabled();
      expect(screen.getByRole('button', { name: 'Edit' })).toBeEnabled();
      expect(screen.getByRole('button', { name: 'Add provider' })).toBeEnabled();
      expect(setRouteWeight).not.toHaveBeenCalled();
    });
  });

  describe('route capabilities in Edit', () => {
    const WIDE = {
      context_length: 1048576,
      max_output_length: 65536,
      input_modalities: ['text', 'image'],
      supports_tools: true,
    };
    const overridden = { ...route, capabilities: WIDE, capabilities_overridden: true };
    const HELP =
      'The gateway applies these to requests through this route. They do not change what the upstream model can do.';

    const renderWithRoute = async (shown: ProviderRoute = route) => {
      vi.mocked(listProviderRoutes).mockResolvedValue({
        provider_options: providerOptions,
        openrouter_provider_options: openRouterProviderOptions,
        routes: [shown],
      });
      vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'featherless', keys: [] });
      render(<ProviderRoutesTab />);
      fireEvent.click(await screen.findByRole('button', { name: 'Edit' }));
      return screen.findByRole('dialog', { name: 'Edit provider route' });
    };

    // models.yaml does not check these four, so a route can serve values this
    // form would refuse, or input without text. Left untouched, they are kept
    // as served: they neither block other edits nor turn into an override.
    const OVER_CONTEXT = { ...ROUTE_CAPABILITIES, context_length: 8192, max_output_length: 16384 };
    const IMAGE_ONLY = { ...ROUTE_CAPABILITIES, input_modalities: ['image'] };
    const UNTOUCHED_NOTE =
      "The values in use do not pass this form's checks. They stay as they are unless you change them.";

    it('keeps served values the form would refuse when only the connection changes', async () => {
      vi.mocked(updateProviderRoute).mockResolvedValue({ ...route, concurrency_limit: 2 });
      const dialog = await renderWithRoute({
        ...route,
        capabilities: OVER_CONTEXT,
        capabilities_baseline: OVER_CONTEXT,
      });

      expect(within(dialog).getByText(UNTOUCHED_NOTE)).toBeInTheDocument();
      expect(within(dialog).queryByText('Max output cannot exceed the context length.')).toBeNull();
      expect(
        within(dialog).queryByText('Fix the context length and max output to save.'),
      ).toBeNull();
      expect(within(dialog).queryByRole('button', { name: 'Restore defaults' })).toBeNull();
      expect(within(dialog).getByText('No changes yet')).toBeVisible();

      fireEvent.change(within(dialog).getByLabelText('Local concurrency limit'), {
        target: { value: '2' },
      });
      expect(within(dialog).getByText('1 unsaved change')).toBeVisible();
      saveRouteEdit();

      await waitFor(() => expect(updateProviderRoute).toHaveBeenCalledTimes(1));
      const body = vi.mocked(updateProviderRoute).mock.calls[0][2];
      expect(body).toEqual(expect.objectContaining({ concurrency_limit: 2 }));
      expect(body).not.toHaveProperty('capabilities');
      expect(body).not.toHaveProperty('reset_capabilities');
      expect(updateProviderRouteCapabilities).not.toHaveBeenCalled();
      expect(resetProviderRouteCapabilities).not.toHaveBeenCalled();
    });

    it('keeps a runtime route served over the token limit when only its limit changes', async () => {
      const huge = { ...ROUTE_CAPABILITIES, context_length: 20_000_000 };
      const runtime = {
        ...route,
        source: 'runtime' as const,
        capabilities: huge,
        capabilities_baseline: huge,
      };
      vi.mocked(updateProviderRouteCandidate).mockResolvedValue({
        ...runtime,
        concurrency_limit: 3,
      });
      const dialog = await renderWithRoute(runtime);

      fireEvent.change(within(dialog).getByLabelText('Local concurrency limit'), {
        target: { value: '3' },
      });
      saveRouteEdit();

      await waitFor(() => expect(updateProviderRouteCandidate).toHaveBeenCalledTimes(1));
      const body = vi.mocked(updateProviderRouteCandidate).mock.calls[0][2];
      expect(body).toEqual(expect.objectContaining({ concurrency_limit: 3 }));
      expect(body).not.toHaveProperty('capabilities');
      expect(body).not.toHaveProperty('reset_capabilities');
    });

    it('checks served values the form would refuse once they are edited', async () => {
      vi.mocked(updateProviderRouteCapabilities).mockResolvedValue(route);
      const dialog = await renderWithRoute({
        ...route,
        capabilities: OVER_CONTEXT,
        capabilities_baseline: OVER_CONTEXT,
      });

      fireEvent.change(within(dialog).getByLabelText('Max output (tokens)'), {
        target: { value: '12000' },
      });
      expect(
        within(dialog).getByText('Max output cannot exceed the context length.'),
      ).toBeInTheDocument();
      expect(
        within(dialog).getByText('Fix the context length and max output to save.'),
      ).toBeInTheDocument();
      expect(within(dialog).getByRole('button', { name: /Save changes to/ })).toBeDisabled();

      // Changed back, nothing is edited again.
      fireEvent.change(within(dialog).getByLabelText('Max output (tokens)'), {
        target: { value: '16384' },
      });
      expect(within(dialog).getByText('No changes yet')).toBeVisible();

      fireEvent.change(within(dialog).getByLabelText('Max output (tokens)'), {
        target: { value: '4096' },
      });
      saveRouteEdit();
      await waitFor(() => {
        expect(updateProviderRouteCapabilities).toHaveBeenCalledWith(
          'minimax-fast',
          'minimax-fast:featherless-api',
          { ...OVER_CONTEXT, max_output_length: 4096 },
        );
      });
    });

    it('restores defaults the form would refuse by clearing the console values', async () => {
      vi.mocked(resetProviderRouteCapabilities).mockResolvedValue(route);
      const dialog = await renderWithRoute({
        ...route,
        capabilities: WIDE,
        capabilities_baseline: OVER_CONTEXT,
        capabilities_overridden: true,
      });

      fireEvent.click(within(dialog).getByRole('button', { name: 'Restore defaults' }));
      expect(within(dialog).getByRole('button', { name: /Save changes to/ })).toBeEnabled();
      saveRouteEdit();

      await waitFor(() => {
        expect(resetProviderRouteCapabilities).toHaveBeenCalledWith(
          'minimax-fast',
          'minimax-fast:featherless-api',
        );
      });
      expect(updateProviderRouteCapabilities).not.toHaveBeenCalled();
    });

    it('shows no change for served input without text, and saves the connection alone', async () => {
      vi.mocked(updateProviderRoute).mockResolvedValue({ ...route, concurrency_limit: 2 });
      const dialog = await renderWithRoute({
        ...route,
        capabilities: IMAGE_ONLY,
        capabilities_baseline: IMAGE_ONLY,
      });

      expect(within(dialog).getByText('No changes yet')).toBeVisible();
      expect(within(dialog).queryByRole('button', { name: 'Restore defaults' })).toBeNull();
      fireEvent.change(within(dialog).getByLabelText('Local concurrency limit'), {
        target: { value: '2' },
      });
      expect(within(dialog).getByText('1 unsaved change')).toBeVisible();
      saveRouteEdit();

      await waitFor(() => expect(updateProviderRoute).toHaveBeenCalledTimes(1));
      expect(vi.mocked(updateProviderRoute).mock.calls[0][2]).not.toHaveProperty('capabilities');
      expect(updateProviderRouteCapabilities).not.toHaveBeenCalled();
    });

    it('returns a route to defaults without text by clearing, not storing, them', async () => {
      vi.mocked(resetProviderRouteCapabilities).mockResolvedValue(route);
      const dialog = await renderWithRoute({
        ...route,
        capabilities: WIDE,
        capabilities_baseline: IMAGE_ONLY,
        capabilities_overridden: true,
      });

      fireEvent.click(within(dialog).getByRole('button', { name: 'Restore defaults' }));
      saveRouteEdit();

      await waitFor(() => expect(resetProviderRouteCapabilities).toHaveBeenCalledTimes(1));
      expect(updateProviderRouteCapabilities).not.toHaveBeenCalled();
    });

    it('shows the four fields in the Edit form, with no separate button or dialog', async () => {
      const dialog = await renderWithRoute();

      expect(screen.queryByRole('button', { name: /capabilities$/i })).toBeNull();
      expect(screen.getAllByRole('dialog')).toHaveLength(1);
      expect(within(dialog).getByLabelText('Base URL')).toBeInTheDocument();
      expect(within(dialog).getByLabelText('Context length (tokens)')).toHaveValue(196608);
      expect(within(dialog).getByLabelText('Max output (tokens)')).toHaveValue(8192);
      expect(within(dialog).getByLabelText('Image input')).toHaveAttribute('data-value', 'no');
      expect(within(dialog).getByLabelText('Tool calling')).toHaveAttribute('data-value', 'yes');
      // One flat form: the dialog's title is its only heading.
      expect(within(dialog).getAllByRole('heading')).toHaveLength(1);
      expect(within(dialog).getByText(HELP)).toBeInTheDocument();
      expect(
        within(dialog).getByText(
          'Default from model catalog: 196,608 context · 8,192 output · text only · tools',
        ),
      ).toBeInTheDocument();
      expect(within(dialog).queryByRole('button', { name: 'Restore defaults' })).toBeNull();
      expect(within(dialog).getByText('No changes yet')).toBeVisible();
      expect(within(dialog).getByRole('button', { name: /Save changes to/ })).toBeDisabled();
    });

    it('saves a capability-only change in one request, without the route edit or Verify', async () => {
      vi.mocked(updateProviderRouteCapabilities).mockResolvedValue(overridden);
      const dialog = await renderWithRoute();

      fireEvent.change(within(dialog).getByLabelText('Context length (tokens)'), {
        target: { value: '1048576' },
      });
      fireEvent.change(within(dialog).getByLabelText('Max output (tokens)'), {
        target: { value: '65536' },
      });
      chooseValue(within(dialog).getByLabelText('Image input'), 'yes');
      // Three fields changed; Tool calling, untouched, is no change.
      expect(within(dialog).getByText('3 unsaved changes')).toBeVisible();
      expect(updateProviderRouteCapabilities).not.toHaveBeenCalled();

      saveRouteEdit();

      await waitFor(() => {
        expect(updateProviderRouteCapabilities).toHaveBeenCalledWith(
          'minimax-fast',
          'minimax-fast:featherless-api',
          WIDE,
        );
      });
      expect(updateProviderRouteCapabilities).toHaveBeenCalledTimes(1);
      expect(updateProviderRoute).not.toHaveBeenCalled();
      expect(verifyProviderRoute).not.toHaveBeenCalled();
      expect(await screen.findByText('Capabilities edited')).toBeInTheDocument();
      expect(screen.queryByRole('dialog')).toBeNull();
    });

    it('saves a config route and its capabilities with one route edit request', async () => {
      vi.mocked(updateProviderRoute).mockResolvedValue({
        ...route,
        concurrency_limit: 2,
        capabilities: { ...ROUTE_CAPABILITIES, supports_tools: false },
        capabilities_overridden: true,
      });
      const dialog = await renderWithRoute();

      fireEvent.change(within(dialog).getByLabelText('Local concurrency limit'), {
        target: { value: '2' },
      });
      chooseValue(within(dialog).getByLabelText('Tool calling'), 'no');
      expect(within(dialog).getByText('2 unsaved changes')).toBeVisible();
      saveRouteEdit();

      await waitFor(() => {
        expect(updateProviderRoute).toHaveBeenCalledWith(
          'minimax-fast',
          'minimax-fast:featherless-api',
          expect.objectContaining({
            concurrency_limit: 2,
            capabilities: { ...ROUTE_CAPABILITIES, supports_tools: false },
          }),
        );
      });
      expect(updateProviderRoute).toHaveBeenCalledTimes(1);
      expect(updateProviderRouteCapabilities).not.toHaveBeenCalled();
      expect(resetProviderRouteCapabilities).not.toHaveBeenCalled();
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    });

    it('saves a runtime route and its capabilities through the candidate edit', async () => {
      const runtime = { ...route, source: 'runtime' as const };
      vi.mocked(updateProviderRouteCandidate).mockResolvedValue({
        ...runtime,
        concurrency_limit: 3,
        capabilities: { ...ROUTE_CAPABILITIES, max_output_length: 4096 },
        capabilities_overridden: true,
      });
      const dialog = await renderWithRoute(runtime);

      expect(
        within(dialog).getByText(
          'Default from when this route was added: 196,608 context · 8,192 output · text only · tools',
        ),
      ).toBeInTheDocument();
      fireEvent.change(within(dialog).getByLabelText('Local concurrency limit'), {
        target: { value: '3' },
      });
      fireEvent.change(within(dialog).getByLabelText('Max output (tokens)'), {
        target: { value: '4096' },
      });
      saveRouteEdit();

      await waitFor(() => {
        expect(updateProviderRouteCandidate).toHaveBeenCalledWith(
          'minimax-fast',
          'minimax-fast:featherless-api',
          expect.objectContaining({
            concurrency_limit: 3,
            capabilities: { ...ROUTE_CAPABILITIES, max_output_length: 4096 },
          }),
        );
      });
      expect(updateProviderRoute).not.toHaveBeenCalled();
      expect(updateProviderRouteCapabilities).not.toHaveBeenCalled();
    });

    it('restores the defaults in the form only; Cancel writes nothing and Save clears them', async () => {
      vi.mocked(resetProviderRouteCapabilities).mockResolvedValue(route);
      const dialog = await renderWithRoute(overridden);
      expect(screen.getByText('Capabilities edited')).toBeInTheDocument();
      expect(within(dialog).getByLabelText('Context length (tokens)')).toHaveValue(1048576);

      fireEvent.click(within(dialog).getByRole('button', { name: 'Restore defaults' }));
      expect(within(dialog).getByLabelText('Context length (tokens)')).toHaveValue(196608);
      expect(within(dialog).getByLabelText('Max output (tokens)')).toHaveValue(8192);
      expect(within(dialog).getByLabelText('Image input')).toHaveAttribute('data-value', 'no');
      expect(within(dialog).getByText('3 unsaved changes')).toBeVisible();
      expect(resetProviderRouteCapabilities).not.toHaveBeenCalled();

      fireEvent.click(within(dialog).getByRole('button', { name: /^Cancel editing/ }));
      expect(screen.queryByRole('dialog')).toBeNull();
      expect(resetProviderRouteCapabilities).not.toHaveBeenCalled();
      expect(updateProviderRouteCapabilities).not.toHaveBeenCalled();

      // Reopened, it shows what the route serves, not the discarded draft.
      fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
      const reopened = screen.getByRole('dialog', { name: 'Edit provider route' });
      expect(within(reopened).getByLabelText('Context length (tokens)')).toHaveValue(1048576);

      fireEvent.click(within(reopened).getByRole('button', { name: 'Restore defaults' }));
      saveRouteEdit();
      await waitFor(() => {
        expect(resetProviderRouteCapabilities).toHaveBeenCalledWith(
          'minimax-fast',
          'minimax-fast:featherless-api',
        );
      });
      // Cleared, not stored again as values: the route follows its defaults.
      expect(updateProviderRouteCapabilities).not.toHaveBeenCalled();
      expect(updateProviderRoute).not.toHaveBeenCalled();
      await waitFor(() => expect(screen.queryByText('Capabilities edited')).toBeNull());
    });

    it('clears the console values once typed back to the defaults', async () => {
      vi.mocked(resetProviderRouteCapabilities).mockResolvedValue(route);
      const dialog = await renderWithRoute({
        ...route,
        capabilities: { ...ROUTE_CAPABILITIES, supports_tools: false },
        capabilities_overridden: true,
      });

      chooseValue(within(dialog).getByLabelText('Tool calling'), 'yes');
      saveRouteEdit();

      await waitFor(() => expect(resetProviderRouteCapabilities).toHaveBeenCalledTimes(1));
      expect(updateProviderRouteCapabilities).not.toHaveBeenCalled();
    });

    it('restores console values that already equal the defaults only when asked', async () => {
      vi.mocked(resetProviderRouteCapabilities).mockResolvedValue(route);
      const dialog = await renderWithRoute({ ...route, capabilities_overridden: true });
      expect(within(dialog).getByText('No changes yet')).toBeVisible();

      fireEvent.click(within(dialog).getByRole('button', { name: 'Restore defaults' }));
      expect(within(dialog).getByText('1 unsaved change')).toBeVisible();
      saveRouteEdit();

      await waitFor(() => expect(resetProviderRouteCapabilities).toHaveBeenCalledTimes(1));
    });

    it('sends a restore with a target edit in the same request', async () => {
      vi.mocked(updateProviderRoute).mockResolvedValue({ ...route, concurrency_limit: 2 });
      const dialog = await renderWithRoute(overridden);

      fireEvent.click(within(dialog).getByRole('button', { name: 'Restore defaults' }));
      fireEvent.change(within(dialog).getByLabelText('Local concurrency limit'), {
        target: { value: '2' },
      });
      saveRouteEdit();

      await waitFor(() => expect(updateProviderRoute).toHaveBeenCalledTimes(1));
      const body = vi.mocked(updateProviderRoute).mock.calls[0][2];
      expect(body).toEqual(
        expect.objectContaining({ concurrency_limit: 2, reset_capabilities: true }),
      );
      expect(body).not.toHaveProperty('capabilities');
      expect(resetProviderRouteCapabilities).not.toHaveBeenCalled();
    });

    it('says which value blocks saving', async () => {
      const dialog = await renderWithRoute();

      fireEvent.change(within(dialog).getByLabelText('Max output (tokens)'), {
        target: { value: '262144' },
      });

      expect(
        within(dialog).getByText('Max output cannot exceed the context length.'),
      ).toBeInTheDocument();
      expect(
        within(dialog).getByText('Fix the context length and max output to save.'),
      ).toBeInTheDocument();
      expect(within(dialog).getByRole('button', { name: /Save changes to/ })).toBeDisabled();
      expect(updateProviderRouteCapabilities).not.toHaveBeenCalled();
    });

    it("keeps the form and its values when a save fails, with the gateway's reason", async () => {
      const reason = 'provider route candidate changed concurrently; reload and retry';
      // The shared client reads a typed 409 as a signup conflict; the form must not.
      vi.mocked(updateProviderRoute)
        .mockRejectedValueOnce(new APIError('USER_ALREADY_EXISTS', reason, 409))
        .mockResolvedValueOnce({ ...route, concurrency_limit: 2 });
      const dialog = await renderWithRoute();
      fireEvent.change(within(dialog).getByLabelText('Local concurrency limit'), {
        target: { value: '2' },
      });
      fireEvent.change(within(dialog).getByLabelText('Context length (tokens)'), {
        target: { value: '262144' },
      });

      saveRouteEdit();

      const alert = await within(dialog).findByRole('alert');
      expect(alert).toHaveTextContent(reason);
      expect(alert).not.toHaveTextContent('This email is already registered');
      expect(screen.getByRole('dialog', { name: 'Edit provider route' })).toBeInTheDocument();
      expect(within(dialog).getByLabelText('Context length (tokens)')).toHaveValue(262144);
      expect(within(dialog).getByLabelText('Local concurrency limit')).toHaveValue(2);
      expect(within(dialog).getByText('2 unsaved changes')).toBeVisible();
      expect(toast.success).not.toHaveBeenCalled();
      expect(updateProviderRouteCapabilities).not.toHaveBeenCalled();

      saveRouteEdit();
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
      expect(updateProviderRoute).toHaveBeenCalledTimes(2);
      expect(vi.mocked(updateProviderRoute).mock.calls[1][2]).toEqual(
        expect.objectContaining({
          concurrency_limit: 2,
          capabilities: { ...ROUTE_CAPABILITIES, context_length: 262144 },
        }),
      );
    });

    it('holds the fields and a second Save while a save is in flight', async () => {
      let finish!: (value: typeof route) => void;
      vi.mocked(updateProviderRouteCapabilities).mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            finish = resolve as (value: typeof route) => void;
          }),
      );
      const dialog = await renderWithRoute();
      chooseValue(within(dialog).getByLabelText('Tool calling'), 'no');
      saveRouteEdit();

      const saving = within(dialog).getByRole('button', { name: /Save changes to/ });
      expect(saving).toBeDisabled();
      expect(within(dialog).getByLabelText('Context length (tokens)')).toBeDisabled();
      expect(within(dialog).getByLabelText('Tool calling')).toBeDisabled();
      fireEvent.submit(saving.closest('form') as HTMLFormElement);
      expect(updateProviderRouteCapabilities).toHaveBeenCalledTimes(1);

      finish({ ...route, capabilities: { ...ROUTE_CAPABILITIES, supports_tools: false } });
      await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
      expect(updateProviderRouteCapabilities).toHaveBeenCalledTimes(1);
    });

    // As models.yaml can declare a route: inputs the form has no field for.
    const MEDIA = { ...ROUTE_CAPABILITIES, input_modalities: ['text', 'audio', 'video'] };
    const MEDIA_NOTE = 'Also accepts audio and video input, which this form leaves as declared.';

    it('keeps the audio and video a route accepts when saving its other values', async () => {
      vi.mocked(updateProviderRouteCapabilities).mockResolvedValue({
        ...route,
        capabilities: MEDIA,
        capabilities_baseline: MEDIA,
        capabilities_overridden: true,
      });
      const dialog = await renderWithRoute({
        ...route,
        capabilities: MEDIA,
        capabilities_baseline: MEDIA,
      });

      expect(
        within(dialog).getByText(
          'Default from model catalog: 196,608 context · 8,192 output · text, audio and video · tools',
        ),
      ).toBeInTheDocument();
      expect(within(dialog).getByText(MEDIA_NOTE)).toBeInTheDocument();

      fireEvent.change(within(dialog).getByLabelText('Max output (tokens)'), {
        target: { value: '65536' },
      });
      chooseValue(within(dialog).getByLabelText('Image input'), 'yes');
      // The kept modalities are no change, so they are not counted.
      expect(within(dialog).getByText('2 unsaved changes')).toBeVisible();
      saveRouteEdit();

      await waitFor(() => {
        expect(updateProviderRouteCapabilities).toHaveBeenCalledWith(
          'minimax-fast',
          'minimax-fast:featherless-api',
          {
            ...ROUTE_CAPABILITIES,
            max_output_length: 65536,
            input_modalities: ['text', 'image', 'audio', 'video'],
          },
        );
      });
    });

    it('starts an added route with the audio and video the first route accepts', async () => {
      vi.mocked(listProviderRoutes).mockResolvedValue({
        provider_options: providerOptions,
        openrouter_provider_options: openRouterProviderOptions,
        routes: [{ ...route, capabilities: MEDIA, capabilities_baseline: MEDIA }],
      });
      vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'openrouter', keys: [] });
      vi.mocked(createProviderRouteCandidate).mockResolvedValue({
        ...route,
        route_id: 'minimax-fast:openrouter-api',
        route_type: 'on_demand',
        provider: 'openrouter',
        upstream_provider: 'openrouter',
        key_provider: 'openrouter',
        base_url: 'https://openrouter.ai/api/v1',
        provider_model_id: 'minimax/minimax-m2.5',
        endpoint_id: 'minimax-fast:openrouter-api',
        source: 'runtime',
        capabilities: MEDIA,
      });

      render(<ProviderRoutesTab />);

      fireEvent.click(await screen.findByRole('button', { name: 'Add provider' }));
      const form = await screen.findByRole('dialog', { name: 'Add provider route' });
      expect(within(form).getByText(MEDIA_NOTE)).toBeInTheDocument();
      fireEvent.change(screen.getByLabelText('Provider model ID'), {
        target: { value: 'minimax/minimax-m2.5' },
      });
      chooseValue(screen.getByLabelText('OpenRouter routing'), 'sort:throughput');
      fireEvent.click(screen.getByRole('button', { name: 'Verify' }));
      await screen.findByRole('button', { name: 'Verified' });
      expect(verifyProviderRouteCandidate).toHaveBeenCalledWith(
        'minimax-fast',
        expect.objectContaining({ capabilities: MEDIA }),
      );
      expect(createProviderRouteCandidate).not.toHaveBeenCalled();
      fireEvent.click(screen.getByRole('button', { name: 'Add' }));

      await waitFor(() => {
        expect(createProviderRouteCandidate).toHaveBeenCalledWith(
          'minimax-fast',
          expect.objectContaining({ capabilities: MEDIA }),
        );
      });
      expect(createProviderRouteCandidate).toHaveBeenCalledTimes(1);
    });

    describe('reasoning effort levels', () => {
      const EFFORT_MAP = { low: 'high', high: 'xhigh', max: 'max' };
      const mappedRoute: ProviderRoute = {
        ...route,
        reasoning_effort_mappable: true,
        reasoning_efforts_published: null,
      };
      const openMapping = (dialog: HTMLElement) => {
        const summary = within(dialog).getByText('Advanced mapping');
        if (!summary.parentElement?.hasAttribute('open')) fireEvent.click(summary);
      };
      const addRow = (dialog: HTMLElement, level: string, upstream: string) => {
        openMapping(dialog);
        fireEvent.click(within(dialog).getByRole('button', { name: 'Add level' }));
        const rows = within(dialog).getAllByLabelText(/^Public level \d+$/);
        const index = rows.length;
        fireEvent.change(within(dialog).getByLabelText(`Public level ${index}`), {
          target: { value: level },
        });
        fireEvent.change(within(dialog).getByLabelText(`Upstream value ${index}`), {
          target: { value: upstream },
        });
      };

      it('saves a map with the four values, which stay as served', async () => {
        vi.mocked(updateProviderRouteCapabilities).mockResolvedValue({
          ...mappedRoute,
          capabilities: { ...ROUTE_CAPABILITIES, reasoning_effort_map: EFFORT_MAP },
          capabilities_overridden: true,
          reasoning_efforts_published: ['low', 'high', 'max'],
        });
        const dialog = await renderWithRoute(mappedRoute);
        expect(within(dialog).getByText('Reasoning effort levels')).toBeInTheDocument();
        expect(
          within(dialog).getByText('Effort capability has not been declared for this route.'),
        ).toBeInTheDocument();

        for (const [level, upstream] of Object.entries(EFFORT_MAP)) addRow(dialog, level, upstream);
        expect(within(dialog).getByText('1 unsaved change')).toBeVisible();
        saveRouteEdit();

        await waitFor(() => {
          expect(updateProviderRouteCapabilities).toHaveBeenCalledWith(
            'minimax-fast',
            'minimax-fast:featherless-api',
            { ...ROUTE_CAPABILITIES, reasoning_effort_map: EFFORT_MAP },
          );
        });
        expect(updateProviderRoute).not.toHaveBeenCalled();
      });

      it("updates the model's levels on its other routes after a save", async () => {
        const levels = ['low', 'high', 'max'];
        const first: ProviderRoute = {
          ...mappedRoute,
          reasoning_efforts_published: levels,
          model_reasoning_efforts_published: levels,
        };
        const sibling: ProviderRoute = {
          ...first,
          route_id: 'minimax-fast:chutes-api',
          endpoint_id: 'minimax-fast:chutes-api',
          provider: 'chutes',
          upstream_provider: 'chutes',
          key_provider: 'chutes',
          base_url: 'https://llm.chutes.ai/v1',
        };
        vi.mocked(listProviderRoutes).mockResolvedValue({
          provider_options: providerOptions,
          openrouter_provider_options: openRouterProviderOptions,
          routes: [first, sibling],
        });
        vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'featherless', keys: [] });
        vi.mocked(updateProviderRouteCapabilities).mockResolvedValue({
          ...first,
          capabilities: {
            ...ROUTE_CAPABILITIES,
            reasoning_effort_map: { high: 'high', max: 'max' },
          },
          capabilities_overridden: true,
          reasoning_efforts_published: ['high', 'max'],
          model_reasoning_efforts_published: ['high', 'max'],
        });
        render(<ProviderRoutesTab />);
        // The editor names its route by provider: "Save changes to minimax-fast / chutes".
        const openEditor = async (provider: string) => {
          const target = `minimax-fast / ${provider}`;
          const edits = await screen.findAllByRole('button', { name: 'Edit' });
          for (const edit of edits) {
            fireEvent.click(edit);
            const dialog = await screen.findByRole('dialog', { name: 'Edit provider route' });
            if (within(dialog).queryByRole('button', { name: `Save changes to ${target}` })) {
              return dialog;
            }
            fireEvent.click(within(dialog).getByRole('button', { name: /^Cancel editing / }));
            await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
          }
          throw new Error(`no editor for ${target}`);
        };

        const dialog = await openEditor(first.provider);
        addRow(dialog, 'high', 'high');
        addRow(dialog, 'max', 'max');
        saveRouteEdit();
        await waitFor(() => expect(updateProviderRouteCapabilities).toHaveBeenCalledTimes(1));
        await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

        const other = await openEditor(sibling.provider);
        expect(
          within(other).getByText(
            'The model lists high, max in /v1/models, the levels all its routes take.',
          ),
        ).toBeInTheDocument();
        // The sibling still takes low, but the model no longer lists it.
        expect(within(other).queryByText(/which the model lists now/)).toBeNull();
      });

      it('refuses a half-filled or repeated row and blocks Save', async () => {
        const dialog = await renderWithRoute(mappedRoute);
        addRow(dialog, 'low', '');
        expect(
          within(dialog).getByText('Fill in both levels of each row, or remove the row.'),
        ).toBeInTheDocument();
        fireEvent.change(within(dialog).getByLabelText('Upstream value 1'), {
          target: { value: 'high' },
        });
        addRow(dialog, 'low', 'max');
        expect(within(dialog).getByText('Public level "low" is listed twice.')).toBeInTheDocument();
        expect(within(dialog).getByRole('button', { name: /Save changes to/ })).toBeDisabled();
        fireEvent.click(within(dialog).getAllByRole('button', { name: 'Remove' })[1]);
        expect(within(dialog).queryByText('Public level "low" is listed twice.')).toBeNull();
      });

      it('keeps a map set in the console when only the connection changes', async () => {
        const withMap: ProviderRoute = {
          ...mappedRoute,
          capabilities: { ...ROUTE_CAPABILITIES, reasoning_effort_map: EFFORT_MAP },
          capabilities_baseline: ROUTE_CAPABILITIES,
          capabilities_overridden: true,
          reasoning_efforts_published: ['low', 'high', 'max'],
        };
        vi.mocked(updateProviderRoute).mockResolvedValue({ ...withMap, concurrency_limit: 2 });
        const dialog = await renderWithRoute(withMap);
        expect(within(dialog).getByLabelText('Public level 1')).toHaveValue('low');
        expect(within(dialog).getByLabelText('Upstream value 2')).toHaveValue('xhigh');
        expect(
          within(dialog).getByText('Client choices on this route: low, high, max'),
        ).toBeInTheDocument();

        fireEvent.change(within(dialog).getByLabelText('Local concurrency limit'), {
          target: { value: '2' },
        });
        saveRouteEdit();

        await waitFor(() => expect(updateProviderRoute).toHaveBeenCalledTimes(1));
        const body = vi.mocked(updateProviderRoute).mock.calls[0][2];
        expect(body).not.toHaveProperty('capabilities');
        expect(body).not.toHaveProperty('reset_capabilities');
      });

      it('does not copy a models.yaml map into the console when other values change', async () => {
        const yamlMapped: ProviderRoute = {
          ...mappedRoute,
          capabilities: { ...ROUTE_CAPABILITIES, reasoning_effort_map: { high: 'high' } },
          capabilities_baseline: { ...ROUTE_CAPABILITIES, reasoning_effort_map: { high: 'high' } },
          reasoning_efforts_published: ['high'],
        };
        vi.mocked(updateProviderRouteCapabilities).mockResolvedValue(yamlMapped);
        const dialog = await renderWithRoute(yamlMapped);
        expect(within(dialog).getByText('Client choices on this route: high')).toBeVisible();

        fireEvent.change(within(dialog).getByLabelText('Max output (tokens)'), {
          target: { value: '4096' },
        });
        saveRouteEdit();

        await waitFor(() => {
          expect(updateProviderRouteCapabilities).toHaveBeenCalledWith(
            'minimax-fast',
            'minimax-fast:featherless-api',
            { ...ROUTE_CAPABILITIES, max_output_length: 4096 },
          );
        });
      });

      it('returns to the default map by clearing the console values', async () => {
        vi.mocked(resetProviderRouteCapabilities).mockResolvedValue(mappedRoute);
        const dialog = await renderWithRoute({
          ...mappedRoute,
          capabilities: { ...ROUTE_CAPABILITIES, reasoning_effort_map: EFFORT_MAP },
          capabilities_baseline: ROUTE_CAPABILITIES,
          capabilities_overridden: true,
        });

        openMapping(dialog);
        for (let i = 0; i < 3; i += 1) {
          fireEvent.click(within(dialog).getAllByRole('button', { name: 'Remove' })[0]);
        }
        saveRouteEdit();

        await waitFor(() => expect(resetProviderRouteCapabilities).toHaveBeenCalledTimes(1));
        expect(updateProviderRouteCapabilities).not.toHaveBeenCalled();
      });

      it('returns a console map to the default while saving other values', async () => {
        vi.mocked(updateProviderRouteCapabilities).mockResolvedValue(mappedRoute);
        const dialog = await renderWithRoute({
          ...mappedRoute,
          capabilities: {
            ...ROUTE_CAPABILITIES,
            max_output_length: 4096,
            reasoning_effort_map: EFFORT_MAP,
          },
          capabilities_baseline: ROUTE_CAPABILITIES,
          capabilities_overridden: true,
        });

        openMapping(dialog);
        for (let i = 0; i < 3; i += 1) {
          fireEvent.click(within(dialog).getAllByRole('button', { name: 'Remove' })[0]);
        }
        saveRouteEdit();

        // The four stay set in the console; the map is cleared explicitly.
        await waitFor(() => {
          expect(updateProviderRouteCapabilities).toHaveBeenCalledWith(
            'minimax-fast',
            'minimax-fast:featherless-api',
            { ...ROUTE_CAPABILITIES, max_output_length: 4096, reasoning_effort_map: null },
          );
        });
      });

      const presetRoute: ProviderRoute = {
        ...mappedRoute,
        capabilities: { ...ROUTE_CAPABILITIES, reasoning_effort_map: EFFORT_MAP },
        capabilities_baseline: { ...ROUTE_CAPABILITIES, reasoning_effort_map: EFFORT_MAP },
        reasoning_efforts_published: ['low', 'high', 'max'],
        reasoning_effort_source: 'preset',
        reasoning_effort_preset_label: 'Verified test preset',
      };

      it('shows the preset choices and only opens mapping inputs when customized', async () => {
        const dialog = await renderWithRoute(presetRoute);
        expect(
          within(dialog).getByText('Client choices on this route: low, high, max'),
        ).toBeVisible();
        expect(within(dialog).getByText('Preset · Verified test preset')).toBeVisible();
        expect(within(dialog).queryByLabelText('Upstream value 2')).toBeNull();
        openMapping(dialog);
        fireEvent.click(within(dialog).getByRole('button', { name: 'Customize mapping' }));
        expect(within(dialog).getByLabelText('Upstream value 2')).toHaveValue('xhigh');

        vi.mocked(updateProviderRouteCapabilities).mockResolvedValue(presetRoute);
        fireEvent.change(within(dialog).getByLabelText('Max output (tokens)'), {
          target: { value: '4096' },
        });
        saveRouteEdit();
        await waitFor(() => {
          expect(updateProviderRouteCapabilities).toHaveBeenCalledWith(
            'minimax-fast',
            'minimax-fast:featherless-api',
            { ...ROUTE_CAPABILITIES, max_output_length: 4096 },
          );
        });
      });

      it('clears a saved map identical to the preset and keeps other overrides', async () => {
        const dialog = await renderWithRoute({
          ...presetRoute,
          capabilities: { ...presetRoute.capabilities!, max_output_length: 4096 },
          capabilities_overridden: true,
          reasoning_effort_source: 'override',
        });
        vi.mocked(updateProviderRouteCapabilities).mockResolvedValue(presetRoute);
        openMapping(dialog);
        fireEvent.click(
          within(dialog).getByRole('button', { name: 'Use default effort settings' }),
        );
        expect(within(dialog).getByText('Preset · Verified test preset')).toBeVisible();
        saveRouteEdit();
        await waitFor(() => {
          expect(updateProviderRouteCapabilities).toHaveBeenCalledWith(
            'minimax-fast',
            'minimax-fast:featherless-api',
            { ...ROUTE_CAPABILITIES, max_output_length: 4096, reasoning_effort_map: null },
          );
        });
      });

      it('refreshes the preset when the exact upstream model changes', async () => {
        vi.mocked(previewRouteEffortPreset).mockResolvedValueOnce({
          label: 'Second verified preset',
          reasoning_effort_map: { low: 'low', high: 'high', max: 'max' },
        });
        const dialog = await renderWithRoute(presetRoute);
        fireEvent.change(within(dialog).getByLabelText('Provider model ID'), {
          target: { value: 'second-model' },
        });
        expect(await within(dialog).findByText('Preset · Second verified preset')).toBeVisible();
        expect(within(dialog).queryByText('Preset · Verified test preset')).toBeNull();
      });

      it('refreshes the effort preview when only the OpenRouter pin changes', async () => {
        vi.mocked(previewRouteEffortPreset).mockResolvedValueOnce({
          label: 'Pinned endpoint preset',
          reasoning_effort_map: { high: 'high' },
        });
        const dialog = await renderWithRoute({
          ...presetRoute,
          provider: 'openrouter',
          upstream_provider: 'openrouter',
          openrouter_provider: 'deepinfra',
          key_provider: 'openrouter',
          base_url: 'https://openrouter.ai/api/v1',
          provider_model_id: 'vendor/model',
        });
        chooseValue(within(dialog).getByLabelText('OpenRouter routing'), 'provider:parasail');

        expect(await within(dialog).findByText('Preset · Pinned endpoint preset')).toBeVisible();
        expect(previewRouteEffortPreset).toHaveBeenLastCalledWith(
          'openrouter',
          'vendor/model',
          'https://openrouter.ai/api/v1',
          'parasail',
          `${presetRoute.model_id}/${presetRoute.route_id}`,
        );
      });

      it('shows the catalog legacy effort choices before saving a return to its target', async () => {
        vi.mocked(previewRouteEffortPreset).mockResolvedValueOnce({
          reasoning_efforts_published: ['medium', 'high'],
        });
        const dialog = await renderWithRoute(presetRoute);
        fireEvent.change(within(dialog).getByLabelText('Provider model ID'), {
          target: { value: 'original-catalog-model' },
        });

        expect(
          await within(dialog).findByText('Client choices on this route: medium, high'),
        ).toBeVisible();
        expect(within(dialog).getByText('Route configuration')).toBeVisible();
        expect(within(dialog).queryByText('Preset · Verified test preset')).toBeNull();
      });

      it('offers no map on a route whose adapter sends no effort', async () => {
        const dialog = await renderWithRoute({ ...route, reasoning_effort_mappable: false });
        expect(
          within(dialog).getByText(/Its adapter has no reasoning_effort mapping/),
        ).toBeInTheDocument();
        expect(within(dialog).queryByRole('button', { name: 'Add level' })).toBeNull();
      });
    });
  });

  describe('a save that would send the keys to a new host', () => {
    const newHost = 'https://keys.elsewhere.example/v1';
    const prompt = "Send the provider's keys to a new address?";
    const asked = () =>
      new APIError(
        'ADMIN_CONFIRMATION_REQUIRED',
        "Sending the provider's stored API keys where none of its routes sends them needs your " +
          'confirmation: your password, or the code or single sign-on your account confirms with.',
        403,
      );

    beforeEach(() => {
      twoFactor.enabled = false;
      // Answers queued by a test that failed early must not reach the next one.
      vi.mocked(updateProviderRoute).mockReset();
      vi.mocked(createProviderRouteCandidate).mockReset();
      vi.mocked(listProviderRoutes).mockResolvedValue({
        provider_options: providerOptions,
        openrouter_provider_options: openRouterProviderOptions,
        routes: [route],
      });
      vi.mocked(listProviderKeys).mockImplementation(async (provider?: string) =>
        providerKeysResponse(provider),
      );
    });

    async function saveNewBaseUrl() {
      render(<ProviderRoutesTab />);
      fireEvent.click(await screen.findByRole('button', { name: 'Edit' }));
      fireEvent.change(screen.getByLabelText('Base URL'), { target: { value: newHost } });
      saveRouteEdit();
      return screen.findByRole('dialog', { name: prompt });
    }

    const savedBodies = () => vi.mocked(updateProviderRoute).mock.calls.map((call) => call[2]);

    it('asks for the password, then saves again with it', async () => {
      vi.mocked(updateProviderRoute)
        .mockRejectedValueOnce(asked())
        .mockResolvedValueOnce({ ...route, base_url: newHost, source: 'override' });

      const dialog = await saveNewBaseUrl();

      expect(within(dialog).getByText(newHost)).toBeInTheDocument();
      fireEvent.change(within(dialog).getByLabelText('Your password'), {
        target: { value: 'admin-password' },
      });
      fireEvent.click(within(dialog).getByRole('button', { name: 'Save route' }));

      await waitFor(() => expect(updateProviderRoute).toHaveBeenCalledTimes(2));
      const [first, second] = savedBodies();
      expect(first).not.toHaveProperty('password');
      expect(first.base_url).toBe(newHost);
      expect(second).toEqual({ ...first, password: 'admin-password' });
      // The confirmation and the editor both close once the route is saved.
      await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    });

    it('closes only the confirmation on Escape, keeping the edit', async () => {
      vi.mocked(updateProviderRoute).mockRejectedValueOnce(asked());

      const dialog = await saveNewBaseUrl();
      fireEvent.keyDown(dialog, { key: 'Escape' });

      await waitFor(() =>
        expect(screen.queryByRole('dialog', { name: prompt })).not.toBeInTheDocument(),
      );
      expect(screen.getByRole('dialog', { name: /Edit/ })).toBeInTheDocument();
      expect(screen.getByLabelText('Base URL')).toHaveValue(newHost);
    });

    it('keeps the dialog open with the reason a confirmation was refused', async () => {
      vi.mocked(updateProviderRoute)
        .mockRejectedValueOnce(asked())
        .mockRejectedValueOnce(
          new APIError('UNKNOWN_ERROR', 'Current password is incorrect.', 400),
        );

      const dialog = await saveNewBaseUrl();
      fireEvent.click(within(dialog).getByRole('button', { name: 'Save route' }));
      expect(
        await within(dialog).findByText('Enter your password to save this route.'),
      ).toBeInTheDocument();
      expect(updateProviderRoute).toHaveBeenCalledTimes(1);

      fireEvent.change(within(dialog).getByLabelText('Your password'), {
        target: { value: 'guess' },
      });
      fireEvent.click(within(dialog).getByRole('button', { name: 'Save route' }));

      expect(await within(dialog).findByText('Current password is incorrect.')).toBeInTheDocument();
      expect(screen.getByRole('dialog', { name: prompt })).toBeInTheDocument();
      expect(screen.getByRole('dialog', { name: /Edit/ })).toBeInTheDocument();
    });

    it('lets an authenticator confirm without a password', async () => {
      twoFactor.enabled = true;
      vi.mocked(updateProviderRoute)
        .mockRejectedValueOnce(asked())
        .mockResolvedValueOnce({ ...route, base_url: newHost, source: 'override' });

      const dialog = await saveNewBaseUrl();

      expect(within(dialog).queryByLabelText('Your password')).not.toBeInTheDocument();
      expect(
        within(dialog).getByText(/A code from your authenticator app confirms this/),
      ).toBeVisible();
      fireEvent.click(within(dialog).getByRole('button', { name: 'Save route' }));

      await waitFor(() => expect(updateProviderRoute).toHaveBeenCalledTimes(2));
      expect(savedBodies()[1]).toEqual({ ...savedBodies()[0], password: '' });
    });

    it('shows any other refusal in the editor, with nothing to confirm', async () => {
      vi.mocked(updateProviderRoute).mockRejectedValueOnce(
        new APIError('UNKNOWN_ERROR', 'Provider verification failed with HTTP 401', 400),
      );
      render(<ProviderRoutesTab />);
      fireEvent.click(await screen.findByRole('button', { name: 'Edit' }));
      fireEvent.change(screen.getByLabelText('Base URL'), { target: { value: newHost } });
      saveRouteEdit();

      expect(
        await screen.findByText('Provider verification failed with HTTP 401'),
      ).toBeInTheDocument();
      expect(screen.queryByRole('dialog', { name: prompt })).not.toBeInTheDocument();
      expect(updateProviderRoute).toHaveBeenCalledTimes(1);
    });

    it('asks the same before a new route sends the keys to a new host', async () => {
      vi.mocked(createProviderRouteCandidate)
        .mockRejectedValueOnce(asked())
        .mockResolvedValueOnce({
          ...route,
          route_id: 'minimax-fast:openrouter[parasail]-api',
          route_type: 'concurrency',
          provider: 'openrouter',
          upstream_provider: 'openrouter',
          openrouter_provider: 'parasail',
          key_provider: 'openrouter',
          base_url: newHost,
          api_key_id: 'key-1',
          provider_model_id: 'minimax/minimax-m2.5',
          concurrency_limit: 2,
          endpoint_id: 'minimax-fast:openrouter[parasail]-api',
          source: 'runtime',
        });
      render(<ProviderRoutesTab />);
      fireEvent.click(await screen.findByRole('button', { name: 'Add provider' }));
      chooseValue(screen.getByLabelText('Route type'), 'concurrency');
      fireEvent.change(screen.getByLabelText('Provider model ID'), {
        target: { value: 'minimax/minimax-m2.5' },
      });
      chooseValue(screen.getByLabelText('OpenRouter routing'), 'provider:parasail');
      fireEvent.change(screen.getByLabelText('Concurrency limit'), { target: { value: '2' } });
      await waitFor(() => expect(listProviderKeys).toHaveBeenCalledWith('openrouter'));
      chooseValue(screen.getByLabelText('API key'), 'key-1');
      fireEvent.change(screen.getByLabelText('Base URL'), { target: { value: newHost } });
      fireEvent.click(screen.getByRole('button', { name: 'Add' }));

      const dialog = await screen.findByRole('dialog', { name: prompt });
      fireEvent.change(within(dialog).getByLabelText('Your password'), {
        target: { value: 'admin-password' },
      });
      fireEvent.click(within(dialog).getByRole('button', { name: 'Save route' }));

      await waitFor(() => expect(createProviderRouteCandidate).toHaveBeenCalledTimes(2));
      const [first, second] = vi.mocked(createProviderRouteCandidate).mock.calls;
      expect(first[1]).not.toHaveProperty('password');
      expect(first[1].base_url).toBe(newHost);
      expect(second).toEqual(['minimax-fast', { ...first[1], password: 'admin-password' }]);
      expect(await screen.findByText('Runtime added')).toBeInTheDocument();
    });
  });

  describe('creating a model accounts other than administrators may use', () => {
    const prompt = 'Create a model other accounts may use?';
    const asked = () =>
      new APIError(
        'ADMIN_CONFIRMATION_REQUIRED',
        'Creating a model that accounts other than administrators may use needs your ' +
          'confirmation: your password, or the code or single sign-on your account confirms with.',
        403,
      );
    const created = {
      ...route,
      model_id: 'deepseek-v4-flash',
      strategy: 'fixed' as const,
      route_id: 'deepseek-v4-flash:openrouter-api',
      route_type: 'on_demand' as const,
      provider: 'openrouter',
      upstream_provider: 'openrouter',
      key_provider: 'openrouter',
      base_url: 'https://openrouter.ai/api/v1',
      provider_model_id: 'deepseek/deepseek-v4-flash',
      endpoint_id: 'deepseek-v4-flash:openrouter-api',
      source: 'runtime' as const,
    };

    beforeEach(() => {
      twoFactor.enabled = false;
      vi.mocked(createProviderRouteModel).mockReset();
      vi.mocked(listProviderRoutes).mockResolvedValue({
        provider_options: providerOptions,
        openrouter_provider_options: openRouterProviderOptions,
        routes: [route],
      });
      vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'openrouter', keys: [] });
    });

    async function createModelFor(role: string) {
      render(<ProviderRoutesTab />);
      fireEvent.click(await screen.findByRole('button', { name: 'Create model' }));
      fireEvent.change(screen.getByLabelText('Model ID'), {
        target: { value: 'deepseek-v4-flash' },
      });
      chooseValue(screen.getByLabelText('Visibility'), role);
      fireEvent.change(screen.getByLabelText('Provider model ID'), {
        target: { value: 'deepseek/deepseek-v4-flash' },
      });
      fillRuntimeModelPricing();
      fillRuntimeModelCapabilities();
      fireEvent.click(screen.getByRole('button', { name: 'Create' }));
    }

    const sentPayloads = () =>
      vi.mocked(createProviderRouteModel).mock.calls.map((call) => call[0]);

    it('asks for the password, then creates the model with it', async () => {
      vi.mocked(createProviderRouteModel)
        .mockRejectedValueOnce(asked())
        .mockResolvedValueOnce(created);

      await createModelFor('free');
      const dialog = await screen.findByRole('dialog', { name: prompt });

      expect(dialog).toHaveTextContent('deepseek-v4-flash is visible to all users');
      expect(dialog).toHaveTextContent('https://openrouter.ai/api/v1');
      fireEvent.click(within(dialog).getByRole('button', { name: 'Create model' }));
      expect(
        await within(dialog).findByText('Enter your password to create this model.'),
      ).toBeInTheDocument();
      expect(createProviderRouteModel).toHaveBeenCalledTimes(1);

      fireEvent.change(within(dialog).getByLabelText('Your password'), {
        target: { value: 'admin-password' },
      });
      fireEvent.click(within(dialog).getByRole('button', { name: 'Create model' }));

      await waitFor(() => expect(createProviderRouteModel).toHaveBeenCalledTimes(2));
      const [first, second] = sentPayloads();
      expect(first).not.toHaveProperty('password');
      expect(first.required_role).toBe('free');
      expect(second).toEqual({ ...first, password: 'admin-password' });
      await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
      expect(toast.success).toHaveBeenCalledWith('Model created');
    });

    // The gateway asks to confirm an admin-only model when its route sends the
    // keys somewhere new, or when an application has its id reserved, whose
    // users reach it whatever its role.
    it.each([
      [
        'its route sends the keys somewhere new',
        "Sending the provider's stored API keys where none of its routes sends them needs " +
          'your confirmation: your password, or the code or single sign-on your account ' +
          'confirms with.',
      ],
      [
        'an application has its id reserved',
        'Creating a model that accounts other than administrators may use needs your ' +
          'confirmation: your password, or the code or single sign-on your account confirms with.',
      ],
    ])('asks to confirm an admin-only model when %s, naming both reasons', async (_why, detail) => {
      vi.mocked(createProviderRouteModel)
        .mockRejectedValueOnce(new APIError('ADMIN_CONFIRMATION_REQUIRED', detail, 403))
        .mockResolvedValueOnce(created);

      await createModelFor('admin');
      const dialog = await screen.findByRole('dialog', { name: 'Confirm creating this model?' });

      expect(screen.queryByRole('dialog', { name: prompt })).toBeNull();
      expect(dialog).toHaveTextContent('https://openrouter.ai/api/v1');
      expect(dialog).toHaveTextContent("none of the provider's routes uses yet");
      expect(dialog).toHaveTextContent('an application has deepseek-v4-flash reserved');
      fireEvent.change(within(dialog).getByLabelText('Your password'), {
        target: { value: 'admin-password' },
      });
      fireEvent.click(within(dialog).getByRole('button', { name: 'Create model' }));

      await waitFor(() => expect(createProviderRouteModel).toHaveBeenCalledTimes(2));
      const [first, second] = sentPayloads();
      expect(first).not.toHaveProperty('password');
      expect(first.required_role).toBe('admin');
      expect(second).toEqual({ ...first, password: 'admin-password' });
      await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
      expect(toast.success).toHaveBeenCalledWith('Model created');
    });
  });
});

describe('ProviderRoutesTab batch work', () => {
  afterEach(() => {
    cleanup();
  });

  // A server the gateway runs itself, which batch work may use by default.
  const localRoute = {
    ...route,
    route_id: 'minimax-fast:local-8010',
    endpoint_id: 'minimax-fast:local-8010',
    provider: 'vllm',
    base_url: 'http://host.docker.internal:8010',
    batch_allowed: true,
    batch_allowed_default: true,
    batch_allowed_choice: null,
  };
  // A cloud provider, which batch work may not use unless an admin allows it.
  const cloudRoute = {
    ...quotaRoute,
    batch_allowed: false,
    batch_allowed_default: false,
    batch_allowed_choice: null,
  };

  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(listRouteWeights).mockResolvedValue([]);
    vi.mocked(listOffloadRoutes).mockResolvedValue({
      queue_enabled: true,
      max_wait_seconds: 30,
      offload_routes: [],
    });
    vi.mocked(listRoutewiseProbeSamples).mockResolvedValue({ samples: [] });
  });

  function showRoutes(routes: ProviderRoute[]) {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes,
    });
  }

  it('marks the routes batch work may use and says why', async () => {
    showRoutes([localRoute, cloudRoute]);
    render(<ProviderRoutesTab />);

    const badge = await screen.findByTestId(`batch-badge-${localRoute.route_id}`);
    expect(badge).toHaveTextContent('Batch');
    expect(badge.getAttribute('title')).toContain("one of the gateway's own servers");
    // A cloud route takes no batch work by default and carries no badge.
    expect(screen.queryByTestId(`batch-badge-${cloudRoute.route_id}`)).toBeNull();
    expect(
      screen.getByRole('button', { name: `Stop batch work on ${localRoute.route_id}` }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole('button', { name: `Allow batch work on ${cloudRoute.route_id}` }),
    ).toBeInTheDocument();
    // No choice is stored yet, so there is nothing to reset.
    expect(screen.queryByRole('button', { name: /^Batch default for / })).toBeNull();
  });

  it('allows batch work on a cloud route at once, and hands it back to its default', async () => {
    showRoutes([localRoute, cloudRoute]);
    vi.mocked(updateProviderRouteBatch)
      .mockResolvedValueOnce({ ...cloudRoute, batch_allowed: true, batch_allowed_choice: true })
      .mockResolvedValueOnce(cloudRoute);
    render(<ProviderRoutesTab />);

    fireEvent.click(
      await screen.findByRole('button', { name: `Allow batch work on ${cloudRoute.route_id}` }),
    );

    await waitFor(() =>
      expect(updateProviderRouteBatch).toHaveBeenCalledWith('minimax-fast', cloudRoute.route_id, {
        batch_allowed: true,
      }),
    );
    const badge = await screen.findByTestId(`batch-badge-${cloudRoute.route_id}`);
    expect(badge.getAttribute('title')).toContain('An administrator allowed batch work');
    fireEvent.click(
      screen.getByRole('button', { name: `Batch default for ${cloudRoute.route_id}` }),
    );
    await waitFor(() =>
      expect(updateProviderRouteBatch).toHaveBeenLastCalledWith(
        'minimax-fast',
        cloudRoute.route_id,
        { batch_allowed: null },
      ),
    );
    await waitFor(() =>
      expect(screen.queryByTestId(`batch-badge-${cloudRoute.route_id}`)).toBeNull(),
    );
  });

  it("asks first before stopping a model's last batch route", async () => {
    showRoutes([localRoute, cloudRoute]);
    vi.mocked(updateProviderRouteBatch).mockResolvedValue({
      ...localRoute,
      batch_allowed: false,
      batch_allowed_choice: false,
    });
    render(<ProviderRoutesTab />);

    fireEvent.click(
      await screen.findByRole('button', { name: `Stop batch work on ${localRoute.route_id}` }),
    );
    const dialog = screen.getByRole('dialog', { name: 'Stop batch work on minimax-fast?' });
    expect(dialog).toHaveTextContent('queued batch requests fail');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    expect(updateProviderRouteBatch).not.toHaveBeenCalled();

    fireEvent.click(
      screen.getByRole('button', { name: `Stop batch work on ${localRoute.route_id}` }),
    );
    confirmAction('Stop batch work');
    await waitFor(() =>
      expect(updateProviderRouteBatch).toHaveBeenCalledWith('minimax-fast', localRoute.route_id, {
        batch_allowed: false,
      }),
    );
    expect(await screen.findByTestId(`batch-badge-${localRoute.route_id}`)).toHaveTextContent(
      'No batch',
    );
  });

  it('stops batch work on a route at once while another route still takes it', async () => {
    const secondLocal = {
      ...localRoute,
      route_id: 'minimax-fast:local-8011',
      endpoint_id: 'minimax-fast:local-8011',
    };
    showRoutes([localRoute, secondLocal]);
    vi.mocked(updateProviderRouteBatch).mockResolvedValue({
      ...localRoute,
      batch_allowed: false,
      batch_allowed_choice: false,
    });
    render(<ProviderRoutesTab />);

    fireEvent.click(
      await screen.findByRole('button', { name: `Stop batch work on ${localRoute.route_id}` }),
    );

    expect(screen.queryByRole('dialog')).toBeNull();
    await waitFor(() => expect(updateProviderRouteBatch).toHaveBeenCalledTimes(1));
  });
});
