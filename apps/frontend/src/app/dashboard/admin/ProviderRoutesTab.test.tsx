import '@testing-library/jest-dom/vitest';
import {
  act,
  cleanup,
  fireEvent,
  render as renderUi,
  screen,
  waitFor,
  within,
} from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { SiteConfigProvider } from '@/components/providers/SiteConfigProvider';
import { buildTimeSiteConfig } from '@/config/site-config';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import {
  getNimbusDecisions,
  getNimbusModel,
  saveNimbusModel,
  type NimbusInstances,
} from '@/lib/api/nimbus';
import { ProviderRoutesTab } from './ProviderRoutesTab';
import * as providerRouteHelpersModule from './providerRouteHelpers';
import * as leaveGuardModule from './useLeaveGuard';

vi.mock('recharts', () => ({
  Bar: ({ name }: { name?: string }) => (name ? <span>{name}</span> : null),
  BarChart: ({ children }: { children?: ReactNode }) => <div>{children}</div>,
  CartesianGrid: () => null,
  Legend: () => null,
  ResponsiveContainer: ({ children }: { children?: ReactNode }) => <div>{children}</div>,
  Tooltip: () => null,
  XAxis: () => null,
  YAxis: () => null,
}));

vi.mock('@/lib/api/nimbus', async (original) => ({
  ...(await original<typeof import('@/lib/api/nimbus')>()),
  getNimbusModel: vi.fn(),
  getNimbusDecisions: vi.fn(),
  saveNimbusModel: vi.fn(),
}));

const emptyNimbus: NimbusInstances = {
  epoch: 'test',
  revision: 1,
  manager_reachable: true,
  manager_applied: true,
  kv_endpoint_required: false,
  runtime_dir: '/run/nimbus',
  instances: [],
  external_sockets: [],
  model: {
    active: false,
    remote_strategy: 'fixed',
    cloud_ttft: null,
    cloud_max_input_tokens: null,
    engines: [],
  },
};
beforeEach(() => {
  vi.mocked(getNimbusModel).mockResolvedValue(emptyNimbus);
});

/** Whether the page asks before it is left. */
function guarded(): boolean {
  const event = new Event('beforeunload', { cancelable: true });
  window.dispatchEvent(event);
  return event.defaultPrevented;
}

function render(ui: React.ReactElement) {
  const client = new QueryClient({ defaultOptions: { queries: { gcTime: 0 } } });
  return renderUi(ui, {
    wrapper: ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    ),
  });
}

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
      selection_share: [],
      hedge_summary: {
        hedged: 0,
        hedge_rate: 0,
        backup_won: 0,
        backup_win_rate: 0,
      },
      buckets: [],
    }),
  ),
  listModelProviderRoutes: vi.fn(),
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
  listModelProviderRoutes,
  listOffloadRoutes,
  listOpenRouterProviderOptions,
  listProviderKeys,
  listProviderRoutes,
  previewRouteEffortPreset,
  listRouteWeights,
  listRoutewiseProbeSamples,
  listRoutewiseSettings,
  removeProviderRoute,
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
// Loaded with next/dynamic: imported here so that no test waits for the chart library.
import './NimbusDecisionsPanel';
import './RoutewiseDecisionsPanel';
import toast from 'react-hot-toast';
import { APIError } from '@/lib/utils/errors';
import { typeInto } from '@/test-utils/typeInto';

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

const highCoverage = (cloud: number) => ({
  default_effort: 'high',
  levels: [{ effort: 'high', local: 0, cloud }],
});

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

  describe('a router the model catalog sets (nimbus)', () => {
    const localRoute: ProviderRoute = {
      ...route,
      strategy: 'nimbus',
      remote_strategy: 'routewise',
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
    const localTwo: ProviderRoute = {
      ...localRoute,
      route_id: 'engine-2',
      endpoint_id: 'engine-2',
      base_url: 'http://localhost:12004/v1',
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
    const fixedLocal: ProviderRoute = { ...localRoute, remote_strategy: 'fixed' };
    const fixedRemote: ProviderRoute = { ...cloudRoute, remote_strategy: 'fixed' };

    const showRoutes = (routes: ProviderRoute[], snapshot?: NimbusInstances) => {
      vi.mocked(getNimbusModel).mockResolvedValue(
        snapshot ?? {
          ...emptyNimbus,
          model: {
            ...emptyNimbus.model,
            active: routes[0]?.strategy === 'nimbus',
            remote_strategy: routes[0]?.remote_strategy === 'routewise' ? 'routewise' : 'fixed',
            cloud_ttft: { fixed_ms: 100, per_input_token_ms: 0.02 },
          },
        },
      );
      vi.mocked(listProviderRoutes).mockResolvedValue({
        provider_options: providerOptions,
        openrouter_provider_options: openRouterProviderOptions,
        routes,
      });
      render(<ProviderRoutesTab />);
    };

    it('loads Nimbus traffic on expansion, changes the window and resets on model change', async () => {
      const empty = {
        model_id: 'minimax-fast',
        range: '7d' as const,
        bucket_seconds: 21600,
        local: 0,
        remote: 0,
        buckets: [],
      };
      vi.mocked(getNimbusDecisions)
        .mockResolvedValueOnce({
          ...empty,
          range: '24h',
          bucket_seconds: 3600,
          local: 96,
          remote: 4,
          buckets: [{ bucket_start: new Date().toISOString(), local: 96, remote: 4 }],
        })
        .mockResolvedValueOnce(empty)
        .mockRejectedValueOnce(new Error('Statistics unavailable'));
      showRoutes([
        fixedLocal,
        fixedRemote,
        { ...fixedLocal, model_id: 'qwen3-8b', route_id: 'engine-b', endpoint_id: 'engine-b' },
      ]);
      const local = within(await screen.findByTestId('nimbus-local-card'));
      const toggle = local.getByRole('button', { name: 'Nimbus decisions' });
      expect(toggle).toHaveAttribute('aria-expanded', 'false');
      expect(getNimbusDecisions).not.toHaveBeenCalled();
      fireEvent.click(toggle);
      expect(await local.findByText('100 requests · 96.0% Local · 4.0% Remote')).toBeVisible();
      expect(getNimbusDecisions).toHaveBeenCalledWith('minimax-fast', '24h');
      const panel = within(local.getByRole('region', { name: 'Nimbus decisions' }));
      expect(panel.getByText('Local')).toBeVisible();
      expect(panel.getByText('Remote')).toBeVisible();
      expect(panel.queryByText(/SLO|committed|admitted|declined/i)).toBeNull();
      fireEvent.click(panel.getByRole('button', { name: '7d' }));
      expect(await panel.findByText('No Nimbus decisions in this window.')).toBeVisible();
      expect(getNimbusDecisions).toHaveBeenLastCalledWith('minimax-fast', '7d');
      expect(panel.queryByText(/96.0% Local/)).toBeNull();
      chooseValue(screen.getByLabelText('Selected model'), 'qwen3-8b');
      const next = await screen.findByRole('button', { name: 'Nimbus decisions', expanded: false });
      expect(getNimbusDecisions).toHaveBeenCalledTimes(2);
      fireEvent.click(next);
      expect(await screen.findByText('Statistics unavailable')).toBeVisible();
      expect(getNimbusDecisions).toHaveBeenLastCalledWith('qwen3-8b', '24h');
    });

    const cardHeaders = (card: HTMLElement) =>
      Array.from(
        within(card).getByText('Actions').parentElement!.children,
        (cell) => cell.textContent,
      );

    it.each([
      ['nimbus', '/custom/gpu/lease.sock', 'Managed instance'],
      ['fixed', '/opt/nimbus/lease.sock', 'External socket'],
    ])('preserves a Nimbus lease binding under %s routing', async (strategy, socket, label) => {
      vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'local', keys: [] });
      showRoutes([
        {
          ...localRoute,
          strategy,
          configured_strategy: 'nimbus',
          deployment_type: 'self_hosted',
          admission_lease_socket: socket,
          nimbus_instance_id: label === 'Managed instance' ? 'gpu' : null,
        },
        { ...cloudRoute, strategy },
      ]);
      const row = within(
        (await screen.findByText(localRoute.endpoint_id)).closest<HTMLElement>('.grid')!,
      );
      fireEvent.click(row.getByRole('button', { name: 'Edit' }));
      const editor = within(screen.getByRole('dialog'));
      if (label === 'Managed instance') {
        expect(editor.queryByText(socket)).not.toBeInTheDocument();
        expect(editor.getByText(/Managed instance/)).toBeVisible();
      } else {
        expect(editor.getByText(socket).parentElement).toHaveTextContent(label);
      }
      expect(editor.queryByRole('link', { name: 'Nimbus' })).not.toBeInTheDocument();
      expect(editor.getByRole('link', { name: 'model catalog' })).toHaveAttribute(
        'href',
        '/dashboard/admin/routing/models',
      );
      expect(editor.getByLabelText('Override provider')).toBeDisabled();
      expect(editor.getByLabelText('Base URL')).toHaveAttribute('readonly');
      expect(editor.getByLabelText('Deployment type')).toBeDisabled();
      expect(editor.getByLabelText('Provider model ID')).toHaveAttribute('readonly');
      await waitFor(() => expect(editor.getByLabelText('API key')).toBeEnabled());
      fireEvent.click(editor.getByRole('button', { name: 'Verify' }));
      expect(verifyProviderRoute).toHaveBeenCalledWith(
        localRoute.model_id,
        localRoute.route_id,
        expect.objectContaining({ base_url: localRoute.base_url }),
      );
    });

    it('allows switching a catalog Nimbus model live to fixed and back to nimbus', async () => {
      showRoutes([
        { ...localRoute, configured_strategy: 'nimbus' },
        { ...cloudRoute, configured_strategy: 'nimbus' },
      ]);
      const policy = await screen.findByLabelText('Routing policy');
      await screen.findByLabelText('Remote router');
      expect(policy).toHaveTextContent(/^Nimbus$/);
      chooseValue(policy, 'fixed');
      vi.mocked(listProviderRoutes).mockResolvedValue({
        provider_options: providerOptions,
        openrouter_provider_options: openRouterProviderOptions,
        routes: [localRoute, cloudRoute].map((row) => ({
          ...row,
          configured_strategy: 'nimbus',
          strategy: 'fixed',
          remote_strategy: null,
        })),
      });
      const snapshot = {
        ...emptyNimbus,
        model: { ...emptyNimbus.model, cloud_ttft: { fixed_ms: 100, per_input_token_ms: 0.02 } },
      };
      vi.mocked(getNimbusModel).mockResolvedValue(snapshot);
      const save = () =>
        fireEvent.click(
          screen.getByRole('button', { name: 'Save changes to minimax-fast routing policy' }),
        );
      save();
      await screen.findByText('Inactive while policy is Fixed');
      expect(saveNimbusModel).toHaveBeenCalledWith(
        expect.anything(),
        'minimax-fast',
        expect.objectContaining({ strategy: 'fixed' }),
      );
      expect(updateProviderRouteStrategy).not.toHaveBeenCalled();
      await waitFor(() => expect(policy).toBeEnabled());
      chooseValue(policy, 'nimbus');
      save();
      await waitFor(() =>
        expect(saveNimbusModel).toHaveBeenLastCalledWith(
          snapshot,
          'minimax-fast',
          expect.objectContaining({ strategy: 'nimbus' }),
        ),
      );
    });

    it('keeps the selected model and policy stable while adding an engine to a new Nimbus draft', async () => {
      showRoutes([{ ...fixedRemote, strategy: 'fixed' }], emptyNimbus);
      const policy = await screen.findByLabelText('Routing policy');
      chooseValue(policy, 'nimbus');
      await screen.findByText('No local routes configured.');
      vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'sglang', keys: [] });
      fireEvent.click(screen.getByRole('button', { name: 'Add local engine' }));
      expect(screen.getByLabelText('Selected model')).toBeDisabled();
      expect(policy).toBeDisabled();
      expect(
        screen.getByRole('button', { name: 'Discard changes to minimax-fast routing policy' }),
      ).toBeDisabled();
      fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
      fireEvent.change(screen.getByLabelText('Cloud TTFT fixed (ms)'), { target: { value: '20' } });
      fireEvent.change(screen.getByLabelText('Cloud TTFT per input token (ms)'), {
        target: { value: '0' },
      });
      fireEvent.click(
        screen.getByRole('button', { name: 'Save changes to minimax-fast routing policy' }),
      );
      expect(await screen.findByText(/Add or enable a local engine/)).toBeVisible();
      expect(saveNimbusModel).not.toHaveBeenCalled();
    });

    const externalEngine = {
      route_id: 'nimbus-0123456789abcdef',
      instance_id: null,
      base_url: 'http://gpu:30000/v1',
      provider_model_id: 'test-model',
      api_key_id: null,
      weight: 1,
      disabled: false,
      admission_lease_socket: '/external.sock',
    };

    it('uses the scoped policy for warm engines even if the route list still shows Nimbus', async () => {
      const snapshot: NimbusInstances = {
        ...emptyNimbus,
        strategy: 'routewise',
        model: { ...emptyNimbus.model, engines: [externalEngine] },
      };
      showRoutes([fixedRemote], snapshot);
      await screen.findByText('Inactive while policy is RouteWise');
      expect(screen.getByLabelText('Routing policy')).toHaveTextContent('RouteWise');
      expect(screen.queryByLabelText('Cloud TTFT fixed (ms)')).toBeNull();
      fireEvent.click(screen.getByRole('switch', { name: 'Enabled' }));
      await waitFor(() =>
        expect(saveNimbusModel).toHaveBeenCalledWith(
          snapshot,
          'minimax-fast',
          expect.objectContaining({ strategy: 'routewise', remote_strategy: 'fixed' }),
          undefined,
        ),
      );
    });

    it('requires removing engine bindings before deleting the last provider', async () => {
      const snapshot = {
        ...emptyNimbus,
        model: { ...emptyNimbus.model, engines: [externalEngine] },
      };
      showRoutes([{ ...fixedRemote, source: 'runtime', strategy: 'fixed' }], snapshot);
      await screen.findByText('Inactive while policy is Fixed');
      fireEvent.click(
        within(screen.getByTestId('nimbus-remote-card')).getByRole('button', { name: 'Delete' }),
      );
      expect(toast.error).toHaveBeenCalledWith(
        expect.stringContaining('Remove the local Nimbus engines'),
      );
      expect(screen.queryByRole('dialog')).toBeNull();
    });

    it('drops engine controls when removing the last provider deletes the model', async () => {
      showRoutes([{ ...fixedRemote, source: 'runtime', strategy: 'fixed' }], emptyNimbus);
      const policy = await screen.findByLabelText('Routing policy');
      chooseValue(policy, 'nimbus');
      vi.mocked(deleteProviderRouteCandidate).mockResolvedValue({
        model_id: 'minimax-fast',
        strategy: 'fixed',
        provider_options: providerOptions,
        routes: [],
      });
      await screen.findByText('Inactive while policy is Fixed');
      fireEvent.click(
        within(screen.getByTestId('nimbus-remote-card')).getByRole('button', { name: 'Delete' }),
      );
      confirmAction('Delete');
      expect(await screen.findByText('No provider routes available.')).toBeVisible();
      expect(screen.queryByTestId('nimbus-local-card')).toBeNull();
      expect(screen.getByLabelText('Routing policy')).toBeDisabled();
    });

    it('requires explicit TTFT before activating a runtime model and preserves the local row', async () => {
      const snapshot = {
        ...emptyNimbus,
        model: { ...emptyNimbus.model, engines: [externalEngine] },
      };
      showRoutes([{ ...fixedRemote, source: 'runtime', strategy: 'fixed' }], snapshot);
      await screen.findByText('Inactive while policy is Fixed');
      expect(getNimbusModel).toHaveBeenCalledWith('minimax-fast');
      chooseValue(screen.getByLabelText('Routing policy'), 'nimbus');
      expect(screen.queryByRole('button', { name: 'Nimbus decisions' })).toBeNull();
      const fixed = screen.getByLabelText('Cloud TTFT fixed (ms)');
      const perToken = screen.getByLabelText('Cloud TTFT per input token (ms)');
      expect(fixed).toHaveValue(null);
      expect(fixed).toHaveAttribute('placeholder', '250');
      expect(perToken).toHaveValue(null);
      expect(perToken).toHaveAttribute('placeholder', '0.04');
      const save = screen.getByRole('button', {
        name: 'Save changes to minimax-fast routing policy',
      });
      fireEvent.click(save);
      expect(await screen.findByText(/Enter both Cloud TTFT/)).toBeVisible();
      expect(saveNimbusModel).not.toHaveBeenCalled();
      fireEvent.change(fixed, { target: { value: '0' } });
      fireEvent.change(perToken, { target: { value: '0.04' } });
      // A typo is refused, not taken as blank (no limit).
      typeInto(screen.getByLabelText('Cloud max input tokens'), '8k');
      fireEvent.click(save);
      expect(await screen.findByText(/must be a positive integer or blank/)).toBeVisible();
      expect(saveNimbusModel).not.toHaveBeenCalled();
      fireEvent.change(screen.getByLabelText('Cloud max input tokens'), {
        target: { value: '8192' },
      });
      chooseValue(screen.getByLabelText('Remote router'), 'routewise');
      fireEvent.click(save);
      await waitFor(() =>
        expect(saveNimbusModel).toHaveBeenCalledWith(snapshot, 'minimax-fast', {
          strategy: 'nimbus',
          remote_strategy: 'routewise',
          engines: [externalEngine],
          cloud_ttft: { fixed_ms: 0, per_input_token_ms: 0.04 },
          cloud_max_input_tokens: 8192,
        }),
      );
    });

    it('keeps a dynamic route out of the generic route actions and applies edits without switching strategy', async () => {
      const engine = {
        route_id: 'nimbus-0123456789abcdef',
        instance_id: null,
        base_url: 'http://gpu:30000/v1',
        provider_model_id: 'test-model',
        api_key_id: null,
        weight: 1,
        disabled: false,
        admission_lease_socket: '/external.sock',
      };
      const snapshot = {
        ...emptyNimbus,
        model: {
          ...emptyNimbus.model,
          active: true,
          cloud_ttft: { fixed_ms: 500, per_input_token_ms: 0.05 },
          engines: [engine],
        },
      };
      showRoutes(
        [{ ...fixedLocal, route_id: engine.route_id, endpoint_id: 'runtime-only' }, fixedRemote],
        snapshot,
      );
      expect(await screen.findByText(/external\.sock/)).toBeVisible();
      expect(screen.queryByText('runtime-only')).not.toBeInTheDocument();
      expect(
        within(screen.getByTestId('nimbus-local-card')).queryByRole('button', {
          name: 'Add local engine',
        }),
      ).not.toBeInTheDocument();
      expect(
        within(screen.getByTestId('nimbus-local-card')).queryByRole('button', { name: 'Delete' }),
      ).not.toBeInTheDocument();
      fireEvent.change(screen.getByLabelText('Cloud TTFT fixed (ms)'), {
        target: { value: '125' },
      });
      fireEvent.click(
        screen.getByRole('button', { name: 'Save changes to minimax-fast routing policy' }),
      );
      await waitFor(() =>
        expect(saveNimbusModel).toHaveBeenCalledWith(
          snapshot,
          'minimax-fast',
          expect.objectContaining({
            strategy: 'nimbus',
            cloud_ttft: { fixed_ms: 125, per_input_token_ms: 0.05 },
          }),
        ),
      );
    });

    it('keeps a route change made while an engine edit reads the list again', async () => {
      showRoutes([fixedRemote], {
        ...emptyNimbus,
        model: {
          ...emptyNimbus.model,
          active: true,
          engines: [{ ...externalEngine, disabled: true }],
        },
      });
      vi.mocked(listRouteWeights).mockResolvedValue([]);
      const answers: ((value: Awaited<ReturnType<typeof listProviderRoutes>>) => void)[] = [];
      const [engineSwitch] = await screen.findAllByRole('switch');
      vi.mocked(listProviderRoutes).mockImplementation(
        () => new Promise((resolve) => answers.push(resolve)),
      );
      fireEvent.click(engineSwitch);
      await waitFor(() => expect(answers).toHaveLength(1));

      const disabled = { ...fixedRemote, disabled: true };
      vi.mocked(updateProviderRouteState).mockResolvedValue(disabled);
      fireEvent.click(await screen.findByRole('button', { name: 'Disable' }));
      expect(await screen.findByRole('button', { name: 'Enable' })).toBeInTheDocument();

      const list = (routes: ProviderRoute[]) => ({
        provider_options: providerOptions,
        openrouter_provider_options: openRouterProviderOptions,
        routes,
      });
      await act(async () => answers[0](list([fixedRemote])));
      expect(screen.getByRole('button', { name: 'Enable' })).toBeInTheDocument();

      // Read again, so what the engine edit changed still arrives.
      expect(answers).toHaveLength(2);
      await act(async () => answers[1](list([{ ...disabled, provider_model_id: 'fresh-model' }])));
      expect(screen.getByText(/fresh-model/)).toBeInTheDocument();
    });

    describe('list reads that answer out of order', () => {
      const weights = (value: number) => [
        {
          model_id: fixedRemote.model_id,
          strategy: 'nimbus',
          endpoint_id: fixedRemote.endpoint_id,
          provider: fixedRemote.provider,
          base_url: fixedRemote.base_url,
          yaml_weight: 1,
          override_weight: value,
          effective_weight: value,
        },
      ];
      const routeList = (model: string, disabled = false) => ({
        provider_options: providerOptions,
        openrouter_provider_options: openRouterProviderOptions,
        routes: [{ ...fixedRemote, provider_model_id: model, disabled }],
      });
      type Routes = ReturnType<typeof routeList>;
      type Weights = ReturnType<typeof weights>;

      /** Shows the page, then holds every route list read; each switch click starts one. */
      async function holdRouteReads() {
        vi.mocked(listRouteWeights).mockResolvedValue(weights(1));
        showRoutes([fixedRemote], {
          ...emptyNimbus,
          model: {
            ...emptyNimbus.model,
            active: true,
            engines: [{ ...externalEngine, disabled: true }],
          },
        });
        const reads: { answer: (list: Routes) => void; fail: (reason: Error) => void }[] = [];
        const engineSwitch = await screen.findByRole('switch');
        vi.mocked(listProviderRoutes).mockImplementation(
          () => new Promise((answer, fail) => reads.push({ answer, fail })),
        );
        const editEngine = async () => {
          const before = reads.length;
          await waitFor(() => expect(engineSwitch).toBeEnabled());
          fireEvent.click(engineSwitch);
          await waitFor(() => expect(reads).toHaveLength(before + 1));
        };
        return { reads, editEngine };
      }

      it('shows the newest route list when an older one answers last', async () => {
        const { reads, editEngine } = await holdRouteReads();
        await editEngine();
        await editEngine();

        await act(async () => reads[1].answer(routeList('newer-model')));
        await act(async () => reads[0].answer(routeList('older-model')));

        expect(screen.getByText(/newer-model/)).toBeInTheDocument();
        expect(screen.queryByText(/older-model/)).not.toBeInTheDocument();
      });

      it('shows an older route list when the newer read failed', async () => {
        const { reads, editEngine } = await holdRouteReads();
        await editEngine();
        await editEngine();

        await act(async () => reads[1].fail(new Error('gateway down')));
        await act(async () => reads[0].answer(routeList('older-model')));

        expect(reads).toHaveLength(2);
        expect(screen.getByText(/older-model/)).toBeInTheDocument();
      });

      it('recovers routes when the newer full load failed before Disable', async () => {
        const { reads, editEngine } = await holdRouteReads();
        await editEngine();
        await editEngine();
        await act(async () => reads[1].fail(new Error('gateway down')));

        vi.mocked(updateProviderRouteState).mockResolvedValue({ ...fixedRemote, disabled: true });
        vi.mocked(listRouteWeights).mockResolvedValue(weights(5));
        fireEvent.click(screen.getByRole('button', { name: 'Disable' }));
        await waitFor(() => expect(weightInput()).toHaveValue(5));
        await act(async () => reads[0].answer(routeList('stale-model')));

        expect(reads).toHaveLength(3);
        expect(screen.queryByText(/stale-model/)).not.toBeInTheDocument();
        await act(async () => reads[2].answer(routeList('fresh-model', true)));
        expect(screen.getByText(/fresh-model/)).toBeVisible();
        expect(screen.getByRole('button', { name: 'Enable' })).toBeEnabled();
      });

      async function disableDuringTwoLoads() {
        const { reads, editEngine } = await holdRouteReads();
        await editEngine();
        await editEngine();
        vi.mocked(updateProviderRouteState).mockResolvedValue({ ...fixedRemote, disabled: true });
        vi.mocked(listRouteWeights).mockResolvedValue(weights(5));
        fireEvent.click(screen.getByRole('button', { name: 'Disable' }));
        await waitFor(() => expect(weightInput()).toHaveValue(5));
        return reads;
      }

      it('retries only the newest full load even when a weight-only read starts later', async () => {
        const reads = await disableDuringTwoLoads();
        await act(async () => {
          reads[0].answer(routeList('oldest-model'));
          reads[1].answer(routeList('older-model'));
        });
        expect(reads).toHaveLength(3);
        await act(async () => reads[2].answer(routeList('fresh-model', true)));
        expect(screen.getByText(/fresh-model/)).toBeVisible();
        expect(screen.getByRole('button', { name: 'Enable' })).toBeEnabled();
      });

      it('recovers the routes once when the newer full load fails after Disable', async () => {
        const reads = await disableDuringTwoLoads();
        await act(async () => reads[1].fail(new Error('gateway down')));
        await act(async () => reads[0].answer(routeList('stale-model')));

        expect(reads).toHaveLength(3);
        expect(screen.queryByText(/stale-model/)).not.toBeInTheDocument();
        expect(weightInput()).toHaveValue(5);
        expect(screen.getByRole('button', { name: 'Enable' })).toBeEnabled();
        await act(async () => reads[2].answer(routeList('fresh-model', true)));
        expect(screen.getByText(/fresh-model/)).toBeVisible();
        expect(reads).toHaveLength(3);
      });

      it('stops after a failed recovery even if another edit overtook it', async () => {
        const reads = await disableDuringTwoLoads();
        await act(async () => reads[0].answer(routeList('stale-model')));
        await act(async () => reads[1].fail(new Error('gateway down')));
        expect(reads).toHaveLength(3);

        vi.mocked(updateProviderRouteState).mockResolvedValue(fixedRemote);
        fireEvent.click(screen.getByRole('button', { name: 'Enable' }));
        await screen.findByRole('button', { name: 'Disable' });
        await act(async () => reads[2].fail(new Error('still down')));
        expect(reads).toHaveLength(3);
        expect(toast.error).toHaveBeenCalledWith('Failed to load provider routes: still down');
      });

      /** Disable a route during an engine edit's read, which is then made again. */
      async function disableDuringRead(readWeights: () => Promise<Weights>) {
        const { reads, editEngine } = await holdRouteReads();
        await editEngine();
        vi.mocked(updateProviderRouteState).mockResolvedValue({ ...fixedRemote, disabled: true });
        vi.mocked(listRouteWeights)
          .mockImplementationOnce(readWeights)
          .mockResolvedValue(weights(5));
        fireEvent.click(await screen.findByRole('button', { name: 'Disable' }));
        await screen.findByRole('button', { name: 'Enable' });
        await act(async () => reads[0].answer(routeList('test-model')));
        await waitFor(() => expect(reads).toHaveLength(2));
        await act(async () => reads[1].answer(routeList('test-model', true)));
      }
      const weightInput = () =>
        screen.getByLabelText(`Runtime weight for ${fixedRemote.endpoint_id}`);

      it('shows the weights read with the routes when the read after Disable fails', async () => {
        await disableDuringRead(() => Promise.reject(new Error('gateway down')));

        expect(weightInput()).toHaveValue(5);
      });

      it('keeps the newest weights when the read after Disable answers last', async () => {
        let answer!: (value: Weights) => void;
        await disableDuringRead(() => new Promise((resolve) => (answer = resolve)));
        expect(weightInput()).toHaveValue(5);

        await act(async () => answer(weights(1)));

        expect(weightInput()).toHaveValue(5);
      });
    });

    it('saves Fixed remote and multi-engine local weights from a single bar', async () => {
      vi.mocked(setRouteWeight)
        .mockResolvedValueOnce({ ...fixedLocal, override_weight: 2, effective_weight: 2 })
        .mockResolvedValueOnce({ ...fixedRemote, override_weight: 3, effective_weight: 3 });
      showRoutes([fixedLocal, { ...localTwo, remote_strategy: 'fixed' }, fixedRemote]);

      const localCard = await screen.findByTestId('nimbus-local-card');
      const remoteCard = screen.getByTestId('nimbus-remote-card');
      expect(within(remoteCard).getByRole('heading', { name: 'Remote' })).toBeInTheDocument();
      expect(within(remoteCard).getByText('Fixed')).toBeInTheDocument();
      expect(cardHeaders(remoteCard)).toEqual([
        'Candidate',
        'Target',
        'API key',
        'Weight',
        'Status',
        'Actions',
      ]);
      expect(
        screen.queryByRole('button', { name: /RouteWise decisions/i }),
      ).not.toBeInTheDocument();

      const remoteWeight = within(remoteCard).getByLabelText(
        `Runtime weight for ${fixedRemote.endpoint_id}`,
      );
      fireEvent.change(remoteWeight, { target: { value: '3' } });
      expect(remoteCard).toHaveClass('border-gray-400');
      expect(localCard).not.toHaveClass('border-gray-400');
      fireEvent.change(within(localCard).getByLabelText('Runtime weight for engine'), {
        target: { value: '2' },
      });
      expect(localCard).toHaveClass('border-gray-400');
      const save = screen.getByRole('button', { name: 'Save changes to minimax-fast weights' });
      fireEvent.click(save);
      await waitFor(() => expect(save).not.toBeInTheDocument());
      expect(vi.mocked(setRouteWeight).mock.calls).toEqual([
        ['minimax-fast', 'engine', 2],
        ['minimax-fast', fixedRemote.endpoint_id, 3],
      ]);
      expect(remoteWeight).toHaveValue(3);
      expect(localCard).not.toHaveClass('border-gray-400');
      expect(remoteCard).not.toHaveClass('border-gray-400');
    });

    it('shows Weight editing only on Local with multiple engines and a RouteWise remote pool', async () => {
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
      expect(within(remoteCard).getByText('RouteWise')).toBeInTheDocument();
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
        { ...quotaRoute, strategy: 'nimbus', remote_strategy: 'routewise' },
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
      expect(screen.getByRole('button', { name: 'Nimbus decisions' })).toHaveAttribute(
        'aria-expanded',
        'false',
      );
      expect(getNimbusDecisions).not.toHaveBeenCalled();
      expect(await within(remoteCard).findByTestId('routewise-quota-summary')).toHaveTextContent(
        '4,877 left / 5,000',
      );

      expect(within(remoteCard).queryByText(removed.endpoint_id)).not.toBeInTheDocument();
      const limit = within(remoteCard).getByLabelText(
        `Concurrency limit for ${concurrency.endpoint_id}`,
      );
      expect(limit).toHaveValue(4);
      fireEvent.change(limit, { target: { value: '6' } });
      expect(remoteCard).toHaveClass('border-gray-400');
      expect(screen.getByTestId('nimbus-local-card')).not.toHaveClass('border-gray-400');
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

    it('hides deleted Nimbus routes but keeps disabled routes available to enable', async () => {
      const removed = { ...cloudRoute, route_id: 'removed', endpoint_id: 'removed', removed: true };
      showRoutes([localRoute, { ...cloudRoute, disabled: true }, removed]);
      expect(await screen.findByText('Disabled')).toHaveAttribute(
        'title',
        'This route is excluded from routing.',
      );
      const remote = within(screen.getByTestId('nimbus-remote-card'));
      expect(remote.getByRole('button', { name: 'Enable' })).toBeEnabled();
      expect(remote.queryByText(removed.endpoint_id)).not.toBeInTheDocument();
      expect(remote.queryByRole('button', { name: 'Restore' })).not.toBeInTheDocument();
      expect(screen.queryByTitle(/weight/i)).not.toBeInTheDocument();

      const row = within(screen.getByText(localRoute.endpoint_id).closest<HTMLElement>('.grid')!);
      fireEvent.click(row.getByRole('button', { name: 'Delete' }));
      const dialog = screen.getByRole('dialog');
      expect(dialog).toHaveTextContent('cannot undo this here');
      expect(dialog).not.toHaveTextContent(/restore|weight|add provider/i);
    });

    it('shows an empty Remote card when all remote routes were deleted', async () => {
      showRoutes([fixedLocal, { ...fixedRemote, removed: true }]);
      const remote = within(await screen.findByTestId('nimbus-remote-card'));
      expect(remote.getByText('No remote providers configured.')).toBeVisible();
      expect(remote.getByRole('button', { name: 'Add provider' })).toBeEnabled();
      expect(remote.queryByText('Candidate')).not.toBeInTheDocument();
      expect(remote.queryByText(fixedRemote.endpoint_id)).not.toBeInTheDocument();
    });

    it('offers OpenRouter without listing deleted routes or restore actions', async () => {
      const pin = {
        ...fixedRemote,
        route_id: 'saved-pin',
        endpoint_id: 'edited-endpoint',
        openrouter_provider: 'deepinfra',
        source: 'override' as const,
        disabled: true,
        removed: true,
      };
      const other = { ...fixedRemote, openrouter_provider: 'parasail', removed: true };
      vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'openrouter', keys: [] });
      showRoutes([fixedLocal, other, pin]);

      const remote = within(await screen.findByTestId('nimbus-remote-card'));
      fireEvent.click(remote.getByRole('button', { name: 'Add provider' }));
      const menu = openOptions(screen.getByLabelText('Provider'));
      expect(within(menu).getByRole('option', { name: 'OpenRouter' })).toBeInTheDocument();
      expect(menu).not.toHaveTextContent(/deleted|restore|saved-pin|parasail|deepinfra/i);
    });

    it('describes weights only for the Fixed remote route when the single engine has no weight field', async () => {
      showRoutes([
        { ...fixedLocal, disabled: true },
        { ...fixedRemote, effective_weight: 0 },
      ]);
      const local = within(await screen.findByTestId('nimbus-local-card'));
      const remote = within(screen.getByTestId('nimbus-remote-card'));
      expect(local.queryByLabelText(/weight/i)).not.toBeInTheDocument();
      expect(local.getByText('Disabled')).toHaveAttribute(
        'title',
        'This route is excluded from routing.',
      );
      expect(remote.getByText('Disabled')).toHaveAttribute(
        'title',
        expect.stringContaining('weight is 0'),
      );
      fireEvent.click(remote.getByRole('button', { name: 'Delete' }));
      expect(screen.getByRole('dialog')).not.toHaveTextContent(/restore|add provider/i);
    });

    it.each(['fixed', 'routewise'] as const)(
      'adds a provider_api route with the options for a %s remote pool',
      async (remote) => {
        vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'chutes', keys: [] });
        vi.mocked(createProviderRouteCandidate).mockResolvedValue({
          ...cloudRoute,
          remote_strategy: remote,
          route_id: 'minimax-fast:chutes-api',
          endpoint_id: 'minimax-fast:chutes-api',
          provider: 'chutes',
          upstream_provider: 'chutes',
          key_provider: 'chutes',
          base_url: 'https://llm.chutes.ai/v1',
          deployment_type: 'provider_api',
          source: 'runtime',
        });
        showRoutes([
          { ...localRoute, remote_strategy: remote },
          { ...cloudRoute, remote_strategy: remote },
        ]);
        const remoteCard = await screen.findByTestId('nimbus-remote-card');
        fireEvent.click(within(remoteCard).getByRole('button', { name: 'Add provider' }));
        const dialog = within(screen.getByRole('dialog'));
        expect(dialog.queryByLabelText('Deployment type')).not.toBeInTheDocument();
        const routeType = dialog.getByLabelText('Route type');
        if (remote === 'fixed') {
          expect(routeType.tagName).toBe('OUTPUT');
          expect(routeType).toHaveTextContent('On-demand');
          fireEvent.change(dialog.getByLabelText('Weight'), { target: { value: '2' } });
        } else {
          expect(dialog.queryByLabelText(/weight/i)).not.toBeInTheDocument();
          const options = within(openOptions(routeType));
          for (const name of ['On-demand', 'Quota', 'Concurrency']) {
            expect(options.getByRole('option', { name })).toBeInTheDocument();
          }
          fireEvent.keyDown(routeType, { key: 'Escape' });
        }

        fireEvent.change(dialog.getByLabelText('Provider model ID'), {
          target: { value: 'MiniMaxAI/MiniMax-M2.5' },
        });
        fireEvent.click(dialog.getByRole('button', { name: 'Add' }));
        await waitFor(() =>
          expect(createProviderRouteCandidate).toHaveBeenCalledWith(
            'minimax-fast',
            expect.objectContaining({
              deployment_type: 'provider_api',
              route_type: 'on_demand',
              weight: remote === 'fixed' ? 2 : 1,
            }),
          ),
        );
      },
    );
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
      expect(guarded()).toBe(false);
      fireEvent.change(weight, { target: { value: '3' } });
      expect(policy).toBeDisabled();
      expect(policy).toHaveAttribute('title', HELD);
      // Leaving the page would drop the weight too.
      expect(guarded()).toBe(true);
      discardWeights();
      expect(guarded()).toBe(false);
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

  it('refreshes strict reasoning coverage for only the edited model on zero and reset', async () => {
    const snapshot = (enabled: boolean) => {
      const shared = {
        strategy: 'fixed',
        reasoning_efforts_published: ['high'],
        model_reasoning_coverage: highCoverage(enabled ? 2 : 1),
      };
      return {
        model_id: route.model_id,
        provider_options: providerOptions,
        routes: [
          { ...route, ...shared, effective_weight: enabled ? 1 : 0, reasoning_included: enabled },
          { ...quotaRoute, ...shared, reasoning_included: true },
        ],
      };
    };
    const fixed = { ...route, strategy: 'fixed' };
    const other = { ...fixed, model_id: 'other', route_id: 'other:api', endpoint_id: 'other:api' };
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      routes: [...snapshot(true).routes, other],
    });
    vi.mocked(listModelProviderRoutes)
      .mockResolvedValueOnce(snapshot(false))
      .mockResolvedValueOnce(snapshot(true));
    vi.mocked(listProviderKeys).mockResolvedValue(providerKeysResponse('chutes'));
    vi.mocked(listRouteWeights).mockResolvedValue([]);
    vi.mocked(setRouteWeight).mockResolvedValue({
      ...fixed,
      override_weight: 0,
      effective_weight: 0,
    });
    vi.mocked(clearRouteWeight).mockResolvedValue({ ...fixed, override_weight: null });
    render(<ProviderRoutesTab />);
    const input = await screen.findByLabelText('Runtime weight for minimax-fast:featherless-api');
    fireEvent.change(input, { target: { value: '0' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save changes to minimax-fast weights' }));
    const reset = await screen.findByLabelText(
      'Clear minimax-fast:featherless-api weight override',
    );
    await waitFor(() => expect(reset).toBeEnabled());
    expect(listProviderRoutes).toHaveBeenCalledTimes(1);
    expect(vi.mocked(listModelProviderRoutes).mock.calls).toEqual([[route.model_id]]);
    expect(screen.getByText('Disabled')).toBeVisible();

    // The weight response changes the badge. Only the read updates the sibling's coverage.
    const expectSiblingCoverage = (text: string) => {
      fireEvent.click(screen.getAllByRole('button', { name: 'Edit' })[1]);
      const dialog = within(screen.getByRole('dialog', { name: 'Edit provider route' }));
      expect(dialog.getByText(/minimax-fast \/ chutes/)).toBeVisible();
      expect(dialog.getByText(text)).toBeVisible();
      fireEvent.click(dialog.getByRole('button', { name: 'Close' }));
    };
    expectSiblingCoverage('1 cloud · Cloud only · Single route');

    fireEvent.click(reset);
    const selector = screen.getByLabelText('Selected model');
    await waitFor(() => expect(selector).toBeEnabled());
    expect(input).toHaveValue(1);
    expect(vi.mocked(listModelProviderRoutes).mock.calls).toEqual([
      [route.model_id],
      [route.model_id],
    ]);
    expectSiblingCoverage('2 cloud · Cloud only');
    chooseValue(selector, 'other');
    expect(screen.getByLabelText('Runtime weight for other:api')).toBeVisible();
    expect(listProviderRoutes).toHaveBeenCalledTimes(1);
  });

  it('edits fixed route weights in place, saves each change on Save, and resets one on its click', async () => {
    const fixedRoute = { ...route, strategy: 'fixed', model_reasoning_coverage: highCoverage(1) };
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
    // Both writes kept the weight positive.
    expect(listProviderRoutes).toHaveBeenCalledTimes(1);
    expect(listModelProviderRoutes).not.toHaveBeenCalled();
  });

  describe('a list read that a local write overtakes', () => {
    const fixedRoute = { ...route, strategy: 'fixed' };
    const weight = (value: number) => ({
      model_id: route.model_id,
      strategy: 'fixed',
      endpoint_id: route.endpoint_id,
      provider: route.provider,
      base_url: route.base_url,
      yaml_weight: 1,
      override_weight: value,
      effective_weight: value,
    });
    const routeList = (routes: ProviderRoute[]) => ({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes,
    });

    it('does not retry superseded weight reads and can refresh again after a failure', async () => {
      vi.mocked(listProviderRoutes).mockResolvedValue(
        routeList([fixedRoute, { ...quotaRoute, strategy: 'fixed' }]),
      );
      vi.mocked(updateProviderRouteState).mockImplementation(async (_model, _id, { disabled }) => ({
        ...fixedRoute,
        disabled,
      }));
      render(<ProviderRoutesTab />);
      const input = await screen.findByLabelText(`Runtime weight for ${route.endpoint_id}`);

      type Weights = ReturnType<typeof weight>[];
      const pending: ReturnType<typeof deferred<Weights>>[] = [];
      vi.mocked(listRouteWeights)
        .mockClear()
        .mockImplementation(() => {
          const read = deferred<Weights>();
          pending.push(read);
          return read.promise;
        });
      // Each read finishes one write late. Retrying all of them doubles up on the next read.
      for (const name of ['Disable', 'Enable', 'Disable']) {
        const older = pending.splice(0);
        await act(async () => {
          fireEvent.click(screen.getAllByRole('button', { name })[0]);
        });
        await act(async () => older.forEach((read) => read.resolve([weight(2)])));
      }
      expect(updateProviderRouteState).toHaveBeenCalledTimes(3);
      expect(listRouteWeights).toHaveBeenCalledTimes(3);
      expect(input).toHaveValue(1);

      await act(async () => pending[0].reject(new Error('gateway down')));
      expect(listRouteWeights).toHaveBeenCalledTimes(3);
      vi.mocked(listRouteWeights).mockResolvedValue([weight(5)]);
      fireEvent.click(screen.getByRole('button', { name: 'Enable' }));
      await waitFor(() => expect(input).toHaveValue(5));
      expect(listProviderRoutes).toHaveBeenCalledTimes(1);
    });

    it('keeps a weight saved while the weights were being read', async () => {
      vi.mocked(listProviderRoutes).mockResolvedValue(routeList([fixedRoute]));
      vi.mocked(listRouteWeights).mockResolvedValue([weight(1)]);
      vi.mocked(updateProviderRouteState).mockResolvedValue(fixedRoute);
      vi.mocked(setRouteWeight).mockResolvedValue(weight(3));
      render(<ProviderRoutesTab />);
      const input = await screen.findByLabelText(`Runtime weight for ${route.endpoint_id}`);

      // Disabling reads the weights again; the answer is slow.
      let answer!: (value: ReturnType<typeof weight>[]) => void;
      vi.mocked(listRouteWeights).mockReturnValueOnce(
        new Promise((resolve) => {
          answer = resolve;
        }),
      );
      fireEvent.click(screen.getByRole('button', { name: 'Disable' }));
      await waitFor(() => expect(listRouteWeights).toHaveBeenCalledTimes(2));

      await waitFor(() => expect(input).toBeEnabled());
      fireEvent.change(input, { target: { value: '3' } });
      fireEvent.click(screen.getByRole('button', { name: 'Save changes to minimax-fast weights' }));
      expect(await screen.findByText('Catalog 1 · Effective 3')).toBeInTheDocument();

      vi.mocked(listRouteWeights).mockResolvedValue([weight(3)]);
      await act(async () => answer([weight(1)]));

      expect(listRouteWeights).toHaveBeenCalledTimes(3);
      expect(screen.getByText('Catalog 1 · Effective 3')).toBeInTheDocument();
    });
  });

  it('edits a weight at full precision, so it can be set to its rounded value', async () => {
    const thirds = { ...route, strategy: 'fixed', effective_weight: 0.33333 };
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [thirds],
    });
    vi.mocked(listRouteWeights).mockResolvedValue([]);
    vi.mocked(setRouteWeight).mockRejectedValue(new Error('stop'));
    render(<ProviderRoutesTab />);

    const input = await screen.findByLabelText('Runtime weight for minimax-fast:featherless-api');
    expect(input).toHaveDisplayValue('0.33333');
    fireEvent.change(input, { target: { value: '0.333' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save changes to minimax-fast weights' }));
    await waitFor(() =>
      expect(setRouteWeight).toHaveBeenCalledWith(
        'minimax-fast',
        'minimax-fast:featherless-api',
        0.333,
      ),
    );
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

  it('keeps a deleted config route out of both the table and Add provider', async () => {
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
    vi.mocked(listProviderKeys).mockResolvedValue({ provider: 'openrouter', keys: [] });

    render(<ProviderRoutesTab />);

    const row = (await screen.findAllByText(route.route_id, { selector: 'div' }))[0].parentElement!
      .parentElement as HTMLElement;
    fireEvent.click(within(row).getByRole('button', { name: 'Delete' }));

    const message = screen.getByRole('dialog').textContent!;
    expect(message).toContain('Delete config route minimax-fast:featherless-api');
    expect(message).toContain('stays deleted after restarts');
    expect(message).not.toContain('models.yaml');
    expect(message).toContain('Disable');
    expect(message).not.toMatch(/restore|add provider/i);
    // The model keeps another route, so nothing leaves the catalog: no password.
    expect(within(screen.getByRole('dialog')).queryByLabelText('Your password')).toBeNull();
    expect(removeProviderRoute).not.toHaveBeenCalled();
    confirmAction('Delete');
    await waitFor(() => {
      expect(removeProviderRoute).toHaveBeenCalledWith('minimax-fast', route.route_id, undefined);
    });
    expect(deleteProviderRouteCandidate).not.toHaveBeenCalled();

    await waitFor(() => expect(row).not.toBeInTheDocument());
    expect(screen.queryByText(route.endpoint_id)).not.toBeInTheDocument();
    expect(screen.queryByText('Deleted')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Restore' })).not.toBeInTheDocument();
    expect(screen.getByText(otherRoute.endpoint_id)).toBeVisible();
    expect(toast.success).toHaveBeenCalledWith('Provider route deleted');

    fireEvent.click(screen.getByRole('button', { name: 'Add provider' }));
    const provider = screen.getByLabelText('Provider');
    expect(within(openOptions(provider)).queryByText('Deleted routes')).toBeNull();
    fireEvent.keyDown(provider, { key: 'Escape' });
    chooseValue(screen.getByLabelText('Route type'), 'concurrency');
    const menu = openOptions(provider);
    expect(menu).not.toHaveTextContent(/deleted|restore|featherless/i);
    expect(within(menu).getByRole('option', { name: 'OpenRouter' })).toBeInTheDocument();
  });

  it('does not enable Add provider just because a deleted route exists', async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: [],
      routes: [quotaRoute, { ...route, removed: true }],
    });
    render(<ProviderRoutesTab />);
    await screen.findByText(quotaRoute.endpoint_id);
    expect(screen.getByRole('button', { name: 'Add provider' })).toBeDisabled();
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
      // The hidden route still identifies this as a catalog model.
      showRoutes([{ ...route, removed: true }, addedRoute]);
      vi.mocked(deleteProviderRouteCandidate).mockResolvedValue(gone);
      render(<ProviderRoutesTab />);

      const dialog = await deleteAddedRoute();

      expect(screen.queryByText(route.endpoint_id)).not.toBeInTheDocument();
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

  it.each([
    ['Add provider', 'Provider'],
    ['Edit', 'Override provider'],
  ])(
    '%s keeps the keys of the provider now selected when an earlier list answers last',
    async (open, field) => {
      vi.mocked(listProviderRoutes).mockResolvedValue({
        provider_options: [...providerOptions, labGpuOption],
        openrouter_provider_options: openRouterProviderOptions,
        routes: [route],
      });
      let answerLabGpu!: () => void;
      const key = (provider: string) => ({
        ...providerKeysResponse('openrouter').keys[0],
        id: `${provider}-key`,
        provider,
        label: `${provider} team`,
      });
      vi.mocked(listProviderKeys).mockImplementation(async (provider?: string) => {
        if (provider === 'lab_gpu') await new Promise<void>((resolve) => (answerLabGpu = resolve));
        return { provider: provider!, keys: [key(provider!)] };
      });
      render(<ProviderRoutesTab />);
      fireEvent.click(await screen.findByRole('button', { name: open }));
      const dialog = within(screen.getByRole('dialog'));
      chooseValue(dialog.getByLabelText(field), 'lab_gpu');
      await waitFor(() => expect(listProviderKeys).toHaveBeenCalledWith('lab_gpu'));
      chooseValue(dialog.getByLabelText(field), 'openrouter');
      const keys = () => openOptions(dialog.getByLabelText('API key')).textContent;
      await waitFor(() => expect(keys()).toContain('openrouter team'));

      await act(async () => answerLabGpu());
      expect(keys()).toContain('openrouter team');
      expect(keys()).not.toContain('lab_gpu team');
    },
  );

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
    vi.mocked(deleteProviderRoute).mockResolvedValue({
      ...route,
      endpoint_id: 'minimax-fast:config-api',
    });

    render(<ProviderRoutesTab />);

    fireEvent.click(await screen.findByRole('button', { name: 'Reset config' }));
    vi.mocked(listRouteWeights).mockClear();
    vi.mocked(listOffloadRoutes).mockClear();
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
    // Weights and offload routes are kept by endpoint, which the reset changed.
    expect(listRouteWeights).toHaveBeenCalledTimes(1);
    expect(listOffloadRoutes).toHaveBeenCalledTimes(1);
    expect(screen.queryByText('Edit provider route')).not.toBeInTheDocument();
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
      target: { value: '2e1' },
    });

    await waitFor(() => {
      expect(listProviderKeys).toHaveBeenCalledWith('openrouter');
    });

    chooseValue(screen.getByLabelText('API key'), 'key-1');
    expect(createProviderRouteCandidate).not.toHaveBeenCalled();
    // Submitted directly: happy-dom's own check refuses the exponent a browser takes.
    fireEvent.submit(screen.getByRole('button', { name: 'Add' }).closest('form')!);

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
        concurrency_limit: 20,
        weight: 1,
        capabilities: ROUTE_CAPABILITIES,
      });
    });
    expect(await screen.findByText('Runtime added')).toBeInTheDocument();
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
    const quota = within(dialog).getByLabelText('Local daily quota');
    fireEvent.change(quota, { target: { value: '25e1' } });
    // Submitted directly: happy-dom's own check refuses the exponent a browser takes.
    fireEvent.submit(quota.closest('form')!);

    await waitFor(() => {
      expect(updateProviderRouteCandidate).toHaveBeenCalledWith(
        'minimax-fast',
        'minimax-fast:featherless-api-quota',
        expect.objectContaining({ upstream_provider: 'featherless', quota_limit: 250 }),
      );
    });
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

    it('retries only the unsaved weight after a partial save and a failed coverage read', async () => {
      vi.mocked(listProviderRoutes).mockResolvedValue({
        provider_options: providerOptions,
        openrouter_provider_options: openRouterProviderOptions,
        routes: [fixedRoute, secondFixedRoute].map((row) => ({
          ...row,
          model_reasoning_coverage: highCoverage(2),
        })),
      });
      vi.mocked(listModelProviderRoutes).mockRejectedValueOnce(new Error('read failed'));
      vi.mocked(listRouteWeights).mockResolvedValue([
        weightFor(fixedRoute.endpoint_id, 1),
        weightFor(secondFixedRoute.endpoint_id, 1),
      ]);
      vi.mocked(setRouteWeight)
        .mockResolvedValueOnce(weightFor(fixedRoute.endpoint_id, 0))
        .mockRejectedValueOnce(new Error('write failed'))
        .mockResolvedValueOnce(weightFor(secondFixedRoute.endpoint_id, 4));

      render(<ProviderRoutesTab />);

      fireEvent.change(
        await screen.findByLabelText(`Runtime weight for ${fixedRoute.endpoint_id}`),
        { target: { value: '0' } },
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
      expect(toast.error).toHaveBeenCalledWith(
        'Could not refresh reasoning coverage. Reload before editing mappings.',
      );
      expect(screen.getByLabelText(`Runtime weight for ${fixedRoute.endpoint_id}`)).toHaveValue(0);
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
        ['minimax-fast', fixedRoute.endpoint_id, 0],
        ['minimax-fast', secondFixedRoute.endpoint_id, 4],
        ['minimax-fast', secondFixedRoute.endpoint_id, 4],
      ]);
      expect(listProviderRoutes).toHaveBeenCalledTimes(1);
      expect(vi.mocked(listModelProviderRoutes).mock.calls).toEqual([[fixedRoute.model_id]]);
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
  });

  describe('route capabilities in Edit', () => {
    const WIDE = {
      context_length: 1048576,
      max_output_length: 65536,
      input_modalities: ['text', 'image'],
      supports_tools: true,
    };
    const overridden = { ...route, capabilities: WIDE, capabilities_overridden: true };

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

      it('previews changes to strict route coverage while editing a mapping', async () => {
        const dialog = await renderWithRoute({
          ...mappedRoute,
          self_hosted: false,
          deployment_type: 'provider_api',
          reasoning_included: true,
          reasoning_efforts_published: ['none', 'high'],
          model_reasoning_efforts_published: ['none', 'high', 'max'],
          model_reasoning_coverage: {
            default_effort: 'high',
            levels: [
              { effort: 'none', local: 0, cloud: 1 },
              { effort: 'high', local: 1, cloud: 1 },
              { effort: 'max', local: 1, cloud: 0 },
            ],
          },
        });
        const form = within(dialog);
        expect(form.getByText('high (default)')).toBeVisible();
        expect(form.getByText('1 local · 1 cloud')).toBeVisible();
        expect(form.getByText('1 cloud · Cloud only · Single route')).toBeVisible();
        expect(form.getByText('1 local · Single route')).toBeVisible();
        expect(form.queryByText(/levels all its routes take/)).toBeNull();
        addRow(dialog, 'max', 'max');
        expect(form.getByText('No longer listed')).toBeVisible();
        expect(form.getByText('max').parentElement).toHaveTextContent('1 local · 1 cloud');
        expect(form.getByText('high (default)').parentElement).toHaveTextContent(
          '1 local · Single route',
        );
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
    it('asks to confirm an admin-only model, naming both reasons', async () => {
      const detail =
        'Creating a model that accounts other than administrators may use needs your ' +
        'confirmation: your password, or the code or single sign-on your account confirms with.';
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

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

describe('route dialog state colocation and async guards', () => {
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
    cleanup();
  });

  const openRouterEditRoute: ProviderRoute = {
    ...route,
    route_id: 'minimax-fast:openrouter-api',
    route_type: 'on_demand',
    strategy: 'fixed',
    provider: 'openrouter',
    upstream_provider: 'openrouter',
    openrouter_provider: 'deepinfra',
    key_provider: 'openrouter',
    base_url: 'https://openrouter.ai/api/v1',
    provider_model_id: 'minimax/minimax-m2.5',
    endpoint_id: 'minimax-fast:openrouter-api',
    concurrency_limit: null,
  };

  const otherModelRoute: ProviderRoute = {
    ...route,
    model_id: 'other-model',
    route_id: 'other-model:featherless-api',
    endpoint_id: 'other-model:featherless-api',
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
    vi.mocked(listProviderKeys).mockImplementation(async (provider?: string) =>
      providerKeysResponse(provider),
    );
    vi.mocked(previewRouteEffortPreset).mockResolvedValue(null);
    vi.mocked(listOpenRouterProviderOptions).mockResolvedValue({
      provider_model_id: 'minimax/minimax-m2.5',
      providers: discoveredOpenRouterProviderOptions,
    });
  });

  it('activates leave guard and model lock as soon as Edit or Create dialogs open, and releases them on close', async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route, otherModelRoute],
    });
    render(<ProviderRoutesTab />);

    const selector = await screen.findByLabelText('Selected model');
    await waitFor(() => expect(selector).toHaveAttribute('data-value', 'minimax-fast'));
    const createModelButton = screen.getByRole('button', { name: 'Create model' });

    expect(guarded()).toBe(false);
    expect(selector).toBeEnabled();
    expect(createModelButton).toBeEnabled();

    // Edit dialog locks model switching and activates leave guard immediately on open (before typing).
    fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
    expect(screen.getByRole('dialog', { name: 'Edit provider route' })).toBeInTheDocument();
    expect(guarded()).toBe(true);
    expect(selector).toBeDisabled();
    expect(createModelButton).toBeDisabled();

    fireEvent.keyDown(window, { key: 'Escape' });
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(guarded()).toBe(false);
    expect(selector).toBeEnabled();
    expect(createModelButton).toBeEnabled();

    // Add provider dialog locks immediately on open as well.
    fireEvent.click(screen.getByRole('button', { name: 'Add provider' }));
    expect(screen.getByRole('dialog', { name: 'Add provider route' })).toBeInTheDocument();
    expect(guarded()).toBe(true);
    expect(selector).toBeDisabled();
    expect(createModelButton).toBeDisabled();

    fireEvent.keyDown(window, { key: 'Escape' });
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(guarded()).toBe(false);
    expect(selector).toBeEnabled();

    // Create model dialog locks immediately on open and releases on Close.
    fireEvent.click(createModelButton);
    expect(screen.getByRole('dialog', { name: 'Create model' })).toBeInTheDocument();
    expect(guarded()).toBe(true);
    expect(selector).toBeDisabled();
    expect(createModelButton).toBeDisabled();

    fireEvent.click(
      within(screen.getByRole('dialog', { name: 'Create model' })).getByRole('button', {
        name: 'Close',
      }),
    );
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(guarded()).toBe(false);
    expect(selector).toBeEnabled();
  });

  it('colocates Edit and Create dialog form state so dialog keystrokes do not re-render ProviderRoutesTab', async () => {
    const leaveGuardSpy = vi.spyOn(leaveGuardModule, 'useLeaveGuard');
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route],
    });
    render(<ProviderRoutesTab />);

    fireEvent.click(await screen.findByRole('button', { name: 'Edit' }));
    const editDialog = screen.getByRole('dialog', { name: 'Edit provider route' });
    await waitFor(() => expect(listProviderKeys).toHaveBeenCalledWith('featherless'));

    const parentRendersAfterEditOpen = leaveGuardSpy.mock.calls.length;
    expect(leaveGuardSpy).toHaveBeenLastCalledWith(1);

    fireEvent.change(within(editDialog).getByLabelText('Provider model ID'), {
      target: { value: 'MiniMaxAI/MiniMax-M2.5-a' },
    });
    fireEvent.change(within(editDialog).getByLabelText('Provider model ID'), {
      target: { value: 'MiniMaxAI/MiniMax-M2.5-ab' },
    });
    fireEvent.change(within(editDialog).getByLabelText('Base URL'), {
      target: { value: 'https://api.featherless.ai/v2' },
    });
    fireEvent.change(within(editDialog).getByLabelText('Max output (tokens)'), {
      target: { value: '4096' },
    });

    expect(leaveGuardSpy.mock.calls.length).toBe(parentRendersAfterEditOpen);

    fireEvent.click(within(editDialog).getByRole('button', { name: 'Close' }));
    fireEvent.click(screen.getByRole('button', { name: 'Create model' }));
    const createDialog = screen.getByRole('dialog', { name: 'Create model' });
    await waitFor(() => expect(listProviderKeys).toHaveBeenCalledWith('openrouter'));

    const parentRendersAfterCreateOpen = leaveGuardSpy.mock.calls.length;
    expect(leaveGuardSpy).toHaveBeenLastCalledWith(1);

    fireEvent.change(within(createDialog).getByLabelText('Model ID'), {
      target: { value: 'fresh-model' },
    });
    fireEvent.change(within(createDialog).getByLabelText('Prompt $/M'), {
      target: { value: '0.14' },
    });
    fireEvent.change(within(createDialog).getByLabelText('Completion $/M'), {
      target: { value: '0.28' },
    });
    fireEvent.change(within(createDialog).getByLabelText('Provider model ID'), {
      target: { value: 'vendor/fresh-model' },
    });

    expect(leaveGuardSpy.mock.calls.length).toBe(parentRendersAfterCreateOpen);
  });

  it('ignores delayed 250ms reasoning-effort previews for superseded drafts and closed dialogs', async () => {
    const firstPreview = deferred<Awaited<ReturnType<typeof previewRouteEffortPreset>>>();
    const secondPreview = deferred<Awaited<ReturnType<typeof previewRouteEffortPreset>>>();
    const routeOnePreview = deferred<Awaited<ReturnType<typeof previewRouteEffortPreset>>>();
    vi.mocked(previewRouteEffortPreset)
      .mockReturnValueOnce(firstPreview.promise)
      .mockReturnValueOnce(secondPreview.promise)
      .mockReturnValueOnce(routeOnePreview.promise);

    const secondRoute: ProviderRoute = {
      ...route,
      route_id: 'minimax-fast:featherless-api-2',
      endpoint_id: 'minimax-fast:featherless-api-2',
      provider_model_id: 'MiniMaxAI/MiniMax-M2.6',
    };
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [route, secondRoute],
    });
    render(<ProviderRoutesTab />);

    const editButtons = await screen.findAllByRole('button', { name: 'Edit' });
    fireEvent.click(editButtons[0]);
    const dialog = screen.getByRole('dialog', { name: 'Edit provider route' });
    await waitFor(() => expect(listProviderKeys).toHaveBeenCalledWith('featherless'));

    vi.useFakeTimers();

    fireEvent.change(within(dialog).getByLabelText('Provider model ID'), {
      target: { value: 'vendor/draft-a' },
    });
    await act(async () => {
      vi.advanceTimersByTime(250);
    });
    expect(previewRouteEffortPreset).toHaveBeenCalledTimes(1);

    fireEvent.change(within(dialog).getByLabelText('Provider model ID'), {
      target: { value: 'vendor/draft-b' },
    });
    await act(async () => {
      vi.advanceTimersByTime(250);
    });
    expect(previewRouteEffortPreset).toHaveBeenCalledTimes(2);

    await act(async () => {
      secondPreview.resolve({
        label: 'Preset B',
        reasoning_effort_map: { high: 'max' },
      });
      await Promise.resolve();
    });
    expect(within(dialog).getByText('Preset · Preset B')).toBeVisible();

    // Delayed earlier response arrives after the newer preview and must not overwrite it or the draft.
    await act(async () => {
      firstPreview.resolve({
        label: 'Stale Preset A',
        reasoning_effort_map: { low: 'low' },
      });
      await Promise.resolve();
    });
    expect(within(dialog).getByText('Preset · Preset B')).toBeVisible();
    expect(within(dialog).queryByText('Preset · Stale Preset A')).toBeNull();
    expect(within(dialog).getByLabelText('Provider model ID')).toHaveValue('vendor/draft-b');

    // Trigger one more in-flight preview, close the dialog, switch to another route, and resolve it late.
    fireEvent.change(within(dialog).getByLabelText('Provider model ID'), {
      target: { value: 'vendor/draft-c' },
    });
    await act(async () => {
      vi.advanceTimersByTime(250);
    });
    expect(previewRouteEffortPreset).toHaveBeenCalledTimes(3);

    fireEvent.keyDown(window, { key: 'Escape' });
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();

    fireEvent.click(screen.getAllByRole('button', { name: 'Edit' })[1]);
    const secondDialog = screen.getByRole('dialog', { name: 'Edit provider route' });

    await act(async () => {
      routeOnePreview.resolve({
        label: 'Route 1 Stale Preset',
        reasoning_effort_map: { high: 'xhigh' },
      });
      await Promise.resolve();
    });
    expect(within(secondDialog).queryByText('Preset · Route 1 Stale Preset')).toBeNull();
    expect(within(secondDialog).getByLabelText('Provider model ID')).toHaveValue(
      'MiniMaxAI/MiniMax-M2.6',
    );
  });

  it('ignores delayed 350ms OpenRouter provider discovery responses for older drafts and closed dialogs', async () => {
    const discoverA = deferred<Awaited<ReturnType<typeof listOpenRouterProviderOptions>>>();
    const discoverB = deferred<Awaited<ReturnType<typeof listOpenRouterProviderOptions>>>();
    const discoverBeforeClose =
      deferred<Awaited<ReturnType<typeof listOpenRouterProviderOptions>>>();
    vi.mocked(listOpenRouterProviderOptions)
      .mockReturnValueOnce(discoverA.promise)
      .mockReturnValueOnce(discoverB.promise)
      .mockReturnValueOnce(discoverBeforeClose.promise);

    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [openRouterEditRoute],
    });
    render(<ProviderRoutesTab />);

    const editButton = await screen.findByRole('button', { name: 'Edit' });
    vi.useFakeTimers();

    fireEvent.click(editButton);
    const dialog = screen.getByRole('dialog', { name: 'Edit provider route' });

    await act(async () => {
      vi.advanceTimersByTime(350);
    });
    expect(listOpenRouterProviderOptions).toHaveBeenCalledTimes(1);
    expect(listOpenRouterProviderOptions).toHaveBeenLastCalledWith('minimax/minimax-m2.5');

    fireEvent.change(within(dialog).getByLabelText('Provider model ID'), {
      target: { value: 'other/model-v2' },
    });
    await act(async () => {
      vi.advanceTimersByTime(350);
    });
    expect(listOpenRouterProviderOptions).toHaveBeenCalledTimes(2);
    expect(listOpenRouterProviderOptions).toHaveBeenLastCalledWith('other/model-v2');

    await act(async () => {
      discoverB.resolve({
        provider_model_id: 'other/model-v2',
        providers: [{ provider: 'fresh-provider', label: 'Fresh Provider' }],
      });
      await Promise.resolve();
    });

    // Stale discovery from the previous model ID resolves late and must be ignored.
    await act(async () => {
      discoverA.resolve({
        provider_model_id: 'minimax/minimax-m2.5',
        providers: [{ provider: 'stale-provider', label: 'Stale Provider' }],
      });
      await Promise.resolve();
    });

    const routingSelect = within(dialog).getByLabelText('OpenRouter routing');
    const options = within(openOptions(routingSelect));
    expect(options.getByRole('option', { name: 'Provider: Fresh Provider' })).toBeInTheDocument();
    expect(
      options.queryByRole('option', { name: 'Provider: Stale Provider' }),
    ).not.toBeInTheDocument();
    expect(within(dialog).getByLabelText('Provider model ID')).toHaveValue('other/model-v2');

    // Close Edit, open Add provider, trigger 350ms discovery, close and reopen before resolving.
    fireEvent.keyDown(routingSelect, { key: 'Escape' });
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Add provider' }));
    await act(async () => {
      vi.advanceTimersByTime(350);
    });
    expect(listOpenRouterProviderOptions).toHaveBeenCalledTimes(3);

    fireEvent.keyDown(window, { key: 'Escape' });
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Add provider' }));
    const reopenedDialog = screen.getByRole('dialog', { name: 'Add provider route' });

    await act(async () => {
      discoverBeforeClose.resolve({
        provider_model_id: 'minimax/minimax-m2.5',
        providers: [{ provider: 'closed-dialog-provider', label: 'Closed Dialog Provider' }],
      });
      await Promise.resolve();
    });

    const addRoutingSelect = within(reopenedDialog).getByLabelText('OpenRouter routing');
    const addOptions = within(openOptions(addRoutingSelect));
    expect(
      addOptions.queryByRole('option', { name: 'Provider: Closed Dialog Provider' }),
    ).not.toBeInTheDocument();
  });
});

describe('ProviderRouteRow memoization and synchronous dialog mounting', () => {
  afterEach(() => {
    vi.restoreAllMocks();
    cleanup();
  });

  const makeRowRoute = (index: number, overrides: Partial<ProviderRoute> = {}): ProviderRoute => ({
    ...route,
    strategy: 'fixed',
    route_id: `minimax-fast:featherless-api-${index}`,
    endpoint_id: `minimax-fast:featherless-api-${index}`,
    provider_model_id: `MiniMaxAI/MiniMax-M2.5-${index}`,
    yaml_weight: 1,
    effective_weight: 1,
    ...overrides,
  });

  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(listRouteWeights).mockResolvedValue([]);
    vi.mocked(listOffloadRoutes).mockResolvedValue({
      queue_enabled: true,
      max_wait_seconds: 30,
      offload_routes: [],
    });
    vi.mocked(listRoutewiseProbeSamples).mockResolvedValue({ samples: [] });
    vi.mocked(listProviderKeys).mockImplementation(async (provider?: string) =>
      providerKeysResponse(provider),
    );
    vi.mocked(previewRouteEffortPreset).mockResolvedValue(null);
    vi.mocked(listOpenRouterProviderOptions).mockResolvedValue({
      provider_model_id: 'minimax/minimax-m2.5',
      providers: discoveredOpenRouterProviderOptions,
    });
  });

  it('re-renders only the edited row when typing in a weight input or toggling Edit on a multi-row model', async () => {
    const routes = [makeRowRoute(1), makeRowRoute(2), makeRowRoute(3), makeRowRoute(4)];
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes,
    });

    const rowRenderSpy = vi.spyOn(providerRouteHelpersModule, 'keyLabel');
    render(<ProviderRoutesTab />);

    const row1Weight = await screen.findByLabelText(`Runtime weight for ${routes[0].endpoint_id}`);
    expect(screen.getByLabelText(`Runtime weight for ${routes[3].endpoint_id}`)).toBeVisible();

    rowRenderSpy.mockClear();

    fireEvent.change(row1Weight, { target: { value: '2' } });
    fireEvent.change(row1Weight, { target: { value: '25' } });
    fireEvent.change(row1Weight, { target: { value: '250' } });
    fireEvent.change(row1Weight, { target: { value: '1' } });

    const renderedEndpointsOnWeightTyping = rowRenderSpy.mock.calls.map(
      ([item]) => item.endpoint_id,
    );
    expect(renderedEndpointsOnWeightTyping).toEqual([
      routes[0].endpoint_id,
      routes[0].endpoint_id,
      routes[0].endpoint_id,
      routes[0].endpoint_id,
    ]);

    // Opening and closing Edit on Row 1 only toggles Row 1's isEditing highlight.
    rowRenderSpy.mockClear();
    const editButtons = screen.getAllByRole('button', { name: 'Edit' });
    fireEvent.click(editButtons[0]);
    const dialog = screen.getByRole('dialog', { name: 'Edit provider route' });
    await waitFor(() => expect(listProviderKeys).toHaveBeenCalledWith('featherless'));
    fireEvent.click(within(dialog).getByRole('button', { name: 'Close' }));

    const renderedEndpointsOnEditToggle = rowRenderSpy.mock.calls.map(([item]) => item.endpoint_id);
    expect(renderedEndpointsOnEditToggle).toEqual([routes[0].endpoint_id, routes[0].endpoint_id]);
  });

  it('re-renders only the edited row when typing in a concurrency limit input on a RouteWise model', async () => {
    const concurrencyRoutes = [
      makeRowRoute(1, {
        strategy: 'routewise',
        source: 'runtime',
        route_type: 'concurrency',
        provider: 'openrouter',
        upstream_provider: 'openrouter',
        openrouter_provider: 'deepinfra',
        key_provider: 'openrouter',
        concurrency_limit: 4,
      }),
      makeRowRoute(2, {
        strategy: 'routewise',
        source: 'runtime',
        route_type: 'concurrency',
        provider: 'openrouter',
        upstream_provider: 'openrouter',
        openrouter_provider: 'together',
        key_provider: 'openrouter',
        concurrency_limit: 8,
      }),
      makeRowRoute(3, {
        strategy: 'routewise',
        source: 'runtime',
        route_type: 'concurrency',
        provider: 'openrouter',
        upstream_provider: 'openrouter',
        openrouter_provider: 'novita',
        key_provider: 'openrouter',
        concurrency_limit: 12,
      }),
    ];
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: concurrencyRoutes,
    });

    const rowRenderSpy = vi.spyOn(providerRouteHelpersModule, 'keyLabel');
    render(<ProviderRoutesTab />);

    const row1Limit = await screen.findByLabelText(
      `Concurrency limit for ${concurrencyRoutes[0].endpoint_id}`,
    );
    expect(
      screen.getByLabelText(`Concurrency limit for ${concurrencyRoutes[2].endpoint_id}`),
    ).toBeVisible();

    rowRenderSpy.mockClear();

    fireEvent.change(row1Limit, { target: { value: '10' } });
    fireEvent.change(row1Limit, { target: { value: '12' } });

    expect(rowRenderSpy.mock.calls.map(([item]) => item.endpoint_id)).toEqual([
      concurrencyRoutes[0].endpoint_id,
      concurrencyRoutes[0].endpoint_id,
    ]);
  });

  it('mounts Create model, Add provider, and Edit modal dialogs synchronously on click without an async loading gap', async () => {
    const pendingKeys = deferred<ListProviderApiKeysResponse>();
    vi.mocked(listProviderKeys).mockReturnValue(pendingKeys.promise);
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [makeRowRoute(1)],
    });
    render(<ProviderRoutesTab />);

    const modelSelector = await screen.findByLabelText('Selected model');
    const createModelButton = screen.getByRole('button', { name: 'Create model' });

    // Create model mounts its modal backdrop & dialog on the exact click render before any async resolution.
    fireEvent.click(createModelButton);
    const createDialog = screen.getByRole('dialog', { name: 'Create model' });
    expect(createDialog).toHaveAttribute('aria-modal', 'true');
    expect(modelSelector).toBeDisabled();
    expect(guarded()).toBe(true);
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();

    // Add provider mounts synchronously on click as well.
    fireEvent.click(screen.getByRole('button', { name: 'Add provider' }));
    const addDialog = screen.getByRole('dialog', { name: 'Add provider route' });
    expect(addDialog).toHaveAttribute('aria-modal', 'true');
    expect(modelSelector).toBeDisabled();
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();

    // Edit mounts synchronously on click while provider keys are still in flight.
    fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
    const editDialog = screen.getByRole('dialog', { name: 'Edit provider route' });
    expect(editDialog).toHaveAttribute('aria-modal', 'true');
    expect(modelSelector).toBeDisabled();
    expect(guarded()).toBe(true);

    pendingKeys.resolve(providerKeysResponse('featherless'));
    await waitFor(() => expect(within(editDialog).getByLabelText('API key')).toBeEnabled());
  });
});

describe('ProviderRoutesTab route dialog modal focus isolation', () => {
  afterEach(() => {
    cleanup();
  });

  const fixedRoute: ProviderRoute = {
    ...route,
    strategy: 'fixed',
    route_type: 'on_demand',
    concurrency_limit: null,
  };

  beforeEach(() => {
    vi.clearAllMocks();
    twoFactor.enabled = false;
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: providerOptions,
      openrouter_provider_options: openRouterProviderOptions,
      routes: [fixedRoute],
    });
    vi.mocked(listRouteWeights).mockResolvedValue([
      {
        model_id: fixedRoute.model_id,
        strategy: fixedRoute.strategy,
        endpoint_id: fixedRoute.endpoint_id,
        provider: fixedRoute.provider,
        base_url: fixedRoute.base_url,
        yaml_weight: fixedRoute.yaml_weight,
        override_weight: null,
        effective_weight: fixedRoute.effective_weight,
      },
    ]);
    vi.mocked(listProviderKeys).mockImplementation(async (provider?: string) =>
      providerKeysResponse(provider),
    );
    vi.mocked(listOffloadRoutes).mockResolvedValue({
      queue_enabled: true,
      max_wait_seconds: 30,
      offload_routes: [],
    });
  });

  it('traps focus, inerts background, keeps Select interactive, and restores focus for Edit provider route', async () => {
    render(<ProviderRoutesTab />);
    const editButton = await screen.findByRole('button', { name: 'Edit' });
    const weightInput = screen.getByLabelText(`Runtime weight for ${fixedRoute.endpoint_id}`);
    act(() => editButton.focus());
    fireEvent.click(editButton);

    const dialog = screen.getByRole('dialog', { name: 'Edit provider route' });
    expect(within(dialog).getByLabelText('Override provider')).toHaveFocus();
    expect(weightInput.closest('[inert]')).not.toBeNull();
    expect(dialog.closest('[inert]')).toBeNull();

    const closeButton = within(dialog).getByRole('button', { name: 'Close' });
    const cancelButton = within(dialog).getByRole('button', {
      name: `Cancel editing ${fixedRoute.model_id} / ${fixedRoute.provider}`,
    });
    act(() => cancelButton.focus());
    fireEvent.keyDown(window, { key: 'Tab' });
    expect(closeButton).toHaveFocus();
    fireEvent.keyDown(window, { key: 'Tab', shiftKey: true });
    expect(cancelButton).toHaveFocus();

    // Select portals inside the dialog, stays non-inert, and consumes Escape.
    const deploymentSelect = within(dialog).getByLabelText('Deployment type');
    const listbox = openOptions(deploymentSelect);
    expect(dialog.contains(listbox)).toBe(true);
    expect(listbox.closest('[inert]')).toBeNull();
    fireEvent.keyDown(deploymentSelect, { key: 'Escape' });
    expect(screen.queryByRole('listbox')).not.toBeInTheDocument();
    expect(screen.getByRole('dialog', { name: 'Edit provider route' })).toBeInTheDocument();

    // Close button and Escape both clear inert and restore focus to Edit.
    fireEvent.click(closeButton);
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(weightInput.closest('[inert]')).toBeNull();
    expect(editButton).toHaveFocus();

    fireEvent.click(editButton);
    expect(weightInput.closest('[inert]')).not.toBeNull();
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(weightInput.closest('[inert]')).toBeNull();
    expect(editButton).toHaveFocus();
  });

  it('traps focus, inerts background, and restores focus for Create model and Add provider route', async () => {
    render(<ProviderRoutesTab />);
    const createModelButton = await screen.findByRole('button', { name: 'Create model' });
    const addProviderButton = screen.getByRole('button', { name: 'Add provider' });
    const weightInput = screen.getByLabelText(`Runtime weight for ${fixedRoute.endpoint_id}`);

    act(() => createModelButton.focus());
    fireEvent.click(createModelButton);
    const createDialog = screen.getByRole('dialog', { name: 'Create model' });
    expect(within(createDialog).getByLabelText('Model ID')).toHaveFocus();
    expect(weightInput.closest('[inert]')).not.toBeNull();

    const createClose = within(createDialog).getByRole('button', { name: 'Close' });
    const createCancel = within(createDialog).getByRole('button', { name: 'Cancel' });
    act(() => createCancel.focus());
    fireEvent.keyDown(window, { key: 'Tab' });
    expect(createClose).toHaveFocus();
    fireEvent.keyDown(window, { key: 'Tab', shiftKey: true });
    expect(createCancel).toHaveFocus();

    fireEvent.keyDown(window, { key: 'Escape' });
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(weightInput.closest('[inert]')).toBeNull();
    expect(createModelButton).toHaveFocus();

    act(() => addProviderButton.focus());
    fireEvent.click(addProviderButton);
    const addDialog = screen.getByRole('dialog', { name: 'Add provider route' });
    expect(within(addDialog).getByLabelText('Provider')).toHaveFocus();
    expect(weightInput.closest('[inert]')).not.toBeNull();

    const addClose = within(addDialog).getByRole('button', { name: 'Close' });
    const addCancel = within(addDialog).getByRole('button', { name: 'Cancel' });
    act(() => addCancel.focus());
    fireEvent.keyDown(window, { key: 'Tab' });
    expect(addClose).toHaveFocus();
    fireEvent.keyDown(window, { key: 'Tab', shiftKey: true });
    expect(addCancel).toHaveFocus();

    fireEvent.click(addClose);
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(weightInput.closest('[inert]')).toBeNull();
    expect(addProviderButton).toHaveFocus();
  });

  it('restores focus inside Edit provider route when cancelling a nested ConfirmDialog via Escape or Cancel', async () => {
    const newHost = 'https://proxy.example.test/v1';
    const prompt = "Send the provider's keys to a new address?";
    const pendingSave1 = deferred<ProviderRoute>();
    const pendingSave2 = deferred<ProviderRoute>();
    vi.mocked(updateProviderRoute)
      .mockReturnValueOnce(pendingSave1.promise)
      .mockReturnValueOnce(pendingSave2.promise);

    render(<ProviderRoutesTab />);
    const editButton = await screen.findByRole('button', { name: 'Edit' });
    const weightInput = screen.getByLabelText(`Runtime weight for ${fixedRoute.endpoint_id}`);
    act(() => editButton.focus());
    fireEvent.click(editButton);

    const editDialog = screen.getByRole('dialog', { name: 'Edit provider route' });
    fireEvent.change(within(editDialog).getByLabelText('Base URL'), { target: { value: newHost } });
    const saveButton = within(editDialog).getByRole('button', {
      name: `Save changes to ${fixedRoute.model_id} / ${fixedRoute.provider}`,
    });

    // Simulate Chromium blurring the disabled Save button to document.body while in-flight.
    act(() => {
      saveButton.focus();
      saveButton.blur();
    });
    fireEvent.click(saveButton);
    expect(saveButton).toBeDisabled();
    expect(document.body).toHaveFocus();

    await act(async () => {
      pendingSave1.reject(
        new APIError('ADMIN_CONFIRMATION_REQUIRED', 'Confirm with your password.', 403),
      );
      await Promise.resolve();
    });

    const confirmDialog1 = await screen.findByRole('dialog', { name: prompt });
    expect(confirmDialog1.closest('[inert]')).toBeNull();
    expect(weightInput.closest('[inert]')).not.toBeNull();
    expect(within(confirmDialog1).getByRole('button', { name: 'Cancel' })).toHaveFocus();

    // Tab stays inside ConfirmDialog while Edit provider route yields.
    act(() => within(confirmDialog1).getByRole('button', { name: 'Save route' }).focus());
    fireEvent.keyDown(window, { key: 'Tab' });
    expect(confirmDialog1.contains(document.activeElement)).toBe(true);

    // Cancel path 1: Escape closes only ConfirmDialog and restores focus inside Edit (not body).
    fireEvent.keyDown(window, { key: 'Escape' });
    await waitFor(() =>
      expect(screen.queryByRole('dialog', { name: prompt })).not.toBeInTheDocument(),
    );
    expect(screen.getByRole('dialog', { name: 'Edit provider route' })).toBeInTheDocument();
    expect(weightInput.closest('[inert]')).not.toBeNull();
    expect(document.body).not.toHaveFocus();
    expect(editDialog.contains(document.activeElement)).toBe(true);
    expect(saveButton).toHaveFocus();

    // Cancel path 2: Clicking Cancel in ConfirmDialog also restores focus inside Edit (not body).
    act(() => saveButton.blur());
    fireEvent.click(saveButton);
    expect(document.body).toHaveFocus();
    await act(async () => {
      pendingSave2.reject(
        new APIError('ADMIN_CONFIRMATION_REQUIRED', 'Confirm with your password.', 403),
      );
      await Promise.resolve();
    });
    const confirmDialog2 = await screen.findByRole('dialog', { name: prompt });
    fireEvent.click(within(confirmDialog2).getByRole('button', { name: 'Cancel' }));
    await waitFor(() =>
      expect(screen.queryByRole('dialog', { name: prompt })).not.toBeInTheDocument(),
    );
    expect(document.body).not.toHaveFocus();
    expect(editDialog.contains(document.activeElement)).toBe(true);
    expect(saveButton).toHaveFocus();

    // Closing Edit clears background inert and restores focus to Edit button.
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(weightInput.closest('[inert]')).toBeNull();
    expect(editButton).toHaveFocus();
  });
});
