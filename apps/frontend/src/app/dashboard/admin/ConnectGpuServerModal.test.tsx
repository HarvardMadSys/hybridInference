import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { useState } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ConnectGpuServerModal, suggestedModelId } from './ConnectGpuServerModal';

vi.mock('@/lib/api/admin', () => ({
  createProviderDefinition: vi.fn(),
  createProviderRouteCandidate: vi.fn(),
  createProviderRouteModel: vi.fn(),
  discoverProviderModels: vi.fn(),
  listProviderRoutes: vi.fn(),
  probeProviderDefinition: vi.fn(),
}));

vi.mock('react-hot-toast', () => ({
  default: {
    error: vi.fn(),
    success: vi.fn(),
  },
}));

// The signed-in administrator's authenticator app, as the provider reports it:
// none unless a test gives one, so the password confirms.
const twoFactor = vi.hoisted(() => ({ status: undefined as { enabled: boolean } | undefined }));
vi.mock('@/components/providers/TwoFactorProvider', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/components/providers/TwoFactorProvider')>()),
  useTwoFactor: () => ({ status: twoFactor.status, isPending: false, refresh: async () => {} }),
}));

/** The administrator's single sign-on confirmation; none unless a test gives one. */
const adminSso = vi.hoisted(() => ({
  current: null as null | {
    provider: { id: string; name: string };
    purpose: 'admin_action';
    confirmed: boolean;
    draft: string | null;
    settle: (error?: unknown) => void;
    returnTo: string;
    userId: string;
  },
}));
vi.mock('@/components/features/admin/confirm/adminSsoReauth', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/components/features/admin/confirm/adminSsoReauth')>()),
  useAdminSsoReauth: () => adminSso.current,
  useSpendAdminSso:
    () =>
    async <T,>(write: () => Promise<T>): Promise<T> => {
      try {
        const result = await write();
        adminSso.current?.settle();
        return result;
      } catch (error) {
        adminSso.current?.settle(error);
        throw error;
      }
    },
}));

/**
 * An account that confirms by signing in at Okta, which it has done (the next
 * guarded change needs no password) unless `confirmed` is false.
 */
function signsInAtOkta(confirmed = true) {
  const settle = vi.fn();
  adminSso.current = {
    provider: { id: 'okta', name: 'Okta' },
    purpose: 'admin_action',
    confirmed,
    draft: null,
    settle,
    returnTo: '/dashboard/admin/providers',
    userId: 'u-admin',
  };
  return settle;
}

import toast from 'react-hot-toast';
import { ConfirmDialog } from '@/components/features/configuration/ConfirmDialog';
import {
  createProviderDefinition,
  createProviderRouteCandidate,
  createProviderRouteModel,
  discoverProviderModels,
  listProviderRoutes,
  probeProviderDefinition,
} from '@/lib/api/admin';
import type {
  DiscoverProviderModelsResponse,
  ProviderDefinitionItem,
  ProviderRoute,
} from '@/lib/api/admin';
import { APIError } from '@/lib/utils/errors';

const SECRET = 'typed-gpu-server-key';
const SERVER = 'http://10.0.0.5:8000/v1';
/** The gateway's answer to a save it asks the administrator to confirm. */
const ASKS_TO_CONFIRM =
  "Sending the provider's stored API keys where none of its routes sends them needs your " +
  'confirmation: your password, or the code or single sign-on your account confirms with.';

const LAB_GPU: ProviderDefinitionItem = {
  provider: 'lab_gpu_1',
  display_name: 'Lab GPU 1',
  adapter_kind: 'openai_compat',
  default_base_url: SERVER,
  source: 'custom',
  status: 'active',
  keys_count: 0,
  models_count: 0,
  created_at: null,
  updated_at: null,
};

/** A provider the registry lists already, for another server. */
const OTHER_GPU: ProviderDefinitionItem = {
  ...LAB_GPU,
  provider: 'other_gpu',
  display_name: 'Other GPU',
  default_base_url: 'http://10.0.0.9:8000/v1',
};

const PROBE_OK = {
  ok: true,
  streaming: true,
  first_event_ttft_ms: 40,
  first_content_ttft_ms: 55,
  preview: 'Hello',
};

const QWEN = { id: 'Qwen/Qwen3-8B', owned_by: 'vllm', context_length: 32768 };
const GLM = { id: 'glm-4.6', owned_by: null, context_length: null };

/** The route a chosen model is served by, as Connect sends it. */
function servedBy(providerModelId: string, contextLength: number, maxOutput: number) {
  return {
    route_type: 'on_demand',
    upstream_provider: 'lab_gpu_1',
    base_url: SERVER,
    deployment_type: 'self_hosted',
    provider_model_id: providerModelId,
    weight: 1,
    capabilities: {
      context_length: contextLength,
      max_output_length: maxOutput,
      input_modalities: ['text'],
      supports_tools: false,
    },
  };
}

function renderModal({
  providers = [],
  onConnected = vi.fn().mockResolvedValue(undefined),
}: { providers?: ProviderDefinitionItem[]; onConnected?: () => Promise<void> } = {}) {
  const onClose = vi.fn();
  render(
    <ConnectGpuServerModal
      open
      onClose={onClose}
      onConnected={onConnected}
      providers={providers}
    />,
  );
  return { onClose, onConnected };
}

/** The dialog as the Providers page draws it: closed until its button opens it. */
function WithOpener() {
  const [open, setOpen] = useState(false);
  return (
    <>
      <button type="button" onClick={() => setOpen(true)}>
        Connect GPU server
      </button>
      <ConnectGpuServerModal
        open={open}
        onClose={() => setOpen(false)}
        onConnected={async () => {}}
        providers={[]}
      />
    </>
  );
}

function fillServer({
  key = '',
  name = 'Lab GPU 1',
  baseUrl = `${SERVER}/`,
}: { key?: string; name?: string; baseUrl?: string } = {}) {
  fireEvent.change(screen.getByLabelText('Server name'), { target: { value: name } });
  fireEvent.change(screen.getByLabelText('Base URL'), { target: { value: baseUrl } });
  if (key) fireEvent.change(screen.getByLabelText('API key'), { target: { value: key } });
}

/**
 * Wait until a step of the dialog is open. React shows it before it runs its
 * effects, which move focus to its heading and let Escape close the dialog again.
 */
async function stepOpens(name: string | RegExp) {
  const heading = await screen.findByRole('heading', { name });
  await waitFor(() => expect(heading).toHaveFocus());
}

async function findModels() {
  fireEvent.click(screen.getByRole('button', { name: 'Find models' }));
  await stepOpens('Choose models to serve');
}

function choose(servedId: string) {
  fireEvent.click(screen.getByRole('checkbox', { name: new RegExp(`^${servedId}`) }));
}

/** glm-4.6 lists no context window: the administrator gives one. */
function sizeGlm(contextLength = '8192', maxOutput = '4096') {
  fireEvent.change(screen.getByLabelText('Context length for glm-4.6'), {
    target: { value: contextLength },
  });
  fireEvent.change(screen.getByLabelText('Max output for glm-4.6'), {
    target: { value: maxOutput },
  });
}

function confirmWithPassword() {
  fireEvent.change(screen.getByLabelText('Your password'), {
    target: { value: 'admin-password' },
  });
}

function connect() {
  fireEvent.click(screen.getByRole('button', { name: 'Connect' }));
}

async function connectionResults() {
  await stepOpens(/^GPU server (added|connected)$/);
  return within(screen.getByRole('region', { name: 'Connection results' }));
}

describe('suggestedModelId', () => {
  it.each([
    ['/models/Qwen3-8B/', 'qwen3-8b'],
    ['llama3.1:8b', 'llama3.1-8b'],
    ['::', 'model'],
  ])('offers %s as %s', (served, offered) => {
    expect(suggestedModelId(served)).toBe(offered);
  });
});

describe('ConnectGpuServerModal', () => {
  beforeEach(() => {
    vi.mocked(discoverProviderModels).mockResolvedValue({
      base_url: SERVER,
      models: [QWEN, GLM],
      truncated: false,
    });
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: [],
      routes: [{ model_id: 'glm-4.6' } as ProviderRoute],
    });
    vi.mocked(probeProviderDefinition).mockResolvedValue(PROBE_OK);
    vi.mocked(createProviderDefinition).mockResolvedValue(LAB_GPU);
    vi.mocked(createProviderRouteModel).mockResolvedValue({} as ProviderRoute);
    vi.mocked(createProviderRouteCandidate).mockResolvedValue({} as ProviderRoute);
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    twoFactor.status = undefined;
    adminSso.current = null;
  });

  it('finds the models of a server that takes no key, warning that anyone may use it', async () => {
    renderModal();
    fillServer();

    // Without a key the server is open to whoever reaches it, and the form says so.
    expect(screen.getByText(/Without a key, anyone who can reach this server/)).toBeVisible();
    expect(screen.getByLabelText('Slug')).toHaveValue('lab_gpu_1');
    await findModels();

    expect(discoverProviderModels).toHaveBeenCalledWith({
      default_base_url: `${SERVER}/`,
      api_key: null,
    });
    // Nothing is chosen for the administrator when the server lists several.
    expect(screen.getByRole('checkbox', { name: /^Qwen\/Qwen3-8B/ })).not.toBeChecked();
    expect(screen.getByRole('button', { name: 'Connect' })).toBeDisabled();
    // A server that lists its models to anyone may still need a key to chat.
    expect(screen.getByText(/some, such as TGI, list their models to anyone/)).toBeVisible();
    expect(
      screen.getByText('Requests routed to this server go to its Base URL.', { exact: false }),
    ).toBeVisible();
    expect(createProviderDefinition).not.toHaveBeenCalled();
  });

  it('mentions the stored key only when one was typed', async () => {
    renderModal();
    fillServer({ key: SECRET });
    await findModels();

    expect(
      screen.getByText(
        'Requests routed to this server, and the API key stored for it, go to its Base URL.',
        { exact: false },
      ),
    ).toBeVisible();
    expect(screen.queryByText(/list their models to anyone/)).toBeNull();
  });

  it('chooses the one model a server lists', async () => {
    vi.mocked(discoverProviderModels).mockResolvedValue({
      base_url: SERVER,
      models: [QWEN],
      truncated: false,
    });
    renderModal();
    fillServer();
    await findModels();

    expect(screen.getByRole('checkbox', { name: /^Qwen\/Qwen3-8B/ })).toBeChecked();
    expect(screen.getByLabelText('Gateway model ID for Qwen/Qwen3-8B')).toHaveValue('qwen3-8b');
    // The context window the server reported, and the default output cap, within it.
    expect(screen.getByLabelText('Context length for Qwen/Qwen3-8B')).toHaveValue('32768');
    expect(screen.getByLabelText('Max output for Qwen/Qwen3-8B')).toHaveValue('8192');
    expect(screen.getByText(/for administrators only until you open it to users/)).toBeVisible();
  });

  it('never chooses for the administrator a model that adds a route to an existing one', async () => {
    vi.mocked(discoverProviderModels).mockResolvedValue({
      base_url: SERVER,
      models: [QWEN],
      truncated: false,
    });
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: [],
      routes: [{ model_id: 'qwen3-8b' } as ProviderRoute],
    });
    renderModal();
    fillServer();
    await findModels();

    // The only model listed, but its ID is an existing model's: sending that
    // model's requests here is the administrator's own choice.
    expect(screen.getByRole('checkbox', { name: /^Qwen\/Qwen3-8B/ })).not.toBeChecked();
    choose('Qwen/Qwen3-8B');
    expect(screen.getByText(/Adds a route to the existing model/)).toHaveTextContent(
      'Adds a route to the existing model qwen3-8b, so some of its requests go to this server.',
    );
  });

  it('warns when the gateway cannot say which models exist, and chooses nothing', async () => {
    vi.mocked(discoverProviderModels).mockResolvedValue({
      base_url: SERVER,
      models: [GLM],
      truncated: false,
    });
    vi.mocked(listProviderRoutes).mockRejectedValue(
      new APIError('INTERNAL_ERROR', 'Internal server error', 500),
    );
    renderModal();
    fillServer();
    await findModels();

    expect(screen.getByText(/Existing models could not be checked/)).toBeVisible();
    // Whether glm-4.6 exists is unknown, so it is not chosen for the administrator.
    expect(screen.getByRole('checkbox', { name: /^glm-4\.6/ })).not.toBeChecked();
    choose('glm-4.6');
    sizeGlm();
    expect(screen.getByText(/Creates the model/)).toHaveTextContent(
      'Creates the model glm-4.6, for administrators only until you open it to users.',
    );
    expect(screen.getByLabelText(/^Prompt/)).toBeVisible();
  });

  it('asks no prices when every chosen model adds a route to an existing one', async () => {
    renderModal();
    fillServer();
    await findModels();

    choose('glm-4.6');
    expect(screen.queryByLabelText(/^Prompt/)).toBeNull();
    expect(screen.queryByLabelText(/^Completion/)).toBeNull();
    choose('Qwen/Qwen3-8B');
    expect(screen.getByLabelText(/^Prompt/)).toBeVisible();
  });

  it('checks the server, then adds it, a new model and a route to a model that exists', async () => {
    const { onConnected } = renderModal();
    fillServer();
    await findModels();
    choose('Qwen/Qwen3-8B');
    choose('glm-4.6');

    // glm-4.6 exists, so it gets a route; the server reports no context window for it.
    expect(screen.getByText('Enter the context length in tokens.')).toBeVisible();
    expect(screen.getByRole('button', { name: 'Connect' })).toBeDisabled();
    sizeGlm('131072', '16384');
    expect(screen.getByText(/Adds a route to the existing model/)).toBeVisible();

    // Its Base URL receives requests: the administrator's password confirms it.
    connect();
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Enter your password to connect this server.',
    );
    expect(probeProviderDefinition).not.toHaveBeenCalled();
    expect(createProviderDefinition).not.toHaveBeenCalled();

    confirmWithPassword();
    connect();
    expect(await screen.findByRole('heading', { name: 'GPU server connected' })).toBeVisible();

    // The server is checked with the first chosen model before anything is saved.
    expect(vi.mocked(probeProviderDefinition).mock.calls).toEqual([
      [{ default_base_url: SERVER, api_key: null, probe_model_id: 'Qwen/Qwen3-8B' }],
    ]);
    expect(vi.mocked(probeProviderDefinition).mock.invocationCallOrder[0]).toBeLessThan(
      vi.mocked(createProviderDefinition).mock.invocationCallOrder[0],
    );
    expect(vi.mocked(createProviderDefinition).mock.calls).toEqual([
      [
        {
          provider: 'lab_gpu_1',
          display_name: 'Lab GPU 1',
          adapter_kind: 'openai_compat',
          // The Base URL discovery returned (`found.base_url`), not the one typed: the
          // mock answers without the typed trailing slash only to tell the two apart.
          default_base_url: SERVER,
          api_key: null,
          // Probed with the first chosen model.
          probe_model_id: 'Qwen/Qwen3-8B',
          password: 'admin-password',
        },
      ],
    ]);
    expect(vi.mocked(createProviderRouteModel).mock.calls).toEqual([
      [
        {
          ...servedBy('Qwen/Qwen3-8B', 32768, 8192),
          model_id: 'qwen3-8b',
          strategy: 'fixed',
          required_role: 'admin',
          prices: { prompt: '0', completion: '0' },
          currency: 'USD',
        },
      ],
    ]);
    expect(vi.mocked(createProviderRouteCandidate).mock.calls).toEqual([
      ['glm-4.6', servedBy('glm-4.6', 131072, 16384)],
    ]);
    const results = await connectionResults();
    expect(results.getByText(/^Created/)).toHaveTextContent('Created qwen3-8b');
    expect(results.getByText(/^Added a route to/)).toHaveTextContent('Added a route to glm-4.6');
    expect(results.getByRole('link', { name: 'Routing → Models' })).toBeVisible();
    // The playground reads no model from its address, so the link names none.
    expect(results.getByRole('link', { name: 'Try them in the playground' })).toHaveAttribute(
      'href',
      '/dashboard/playground',
    );
    expect(results.queryByRole('button', { name: 'Try again' })).toBeNull();
    expect(onConnected).toHaveBeenCalledTimes(1);
    expect(toast.success).toHaveBeenCalledWith('GPU server connected');
  });

  it('sends the typed key, and masks it in an error', async () => {
    vi.mocked(discoverProviderModels).mockRejectedValueOnce(
      new APIError('BAD_REQUEST', `Authentication failed. Server said: bad key ${SECRET}`, 400),
    );
    renderModal();
    fillServer({ key: SECRET });
    expect(screen.queryByText(/Without a key, anyone/)).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Find models' }));

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('Authentication failed. Server said: bad key ••••');
    expect(alert).not.toHaveTextContent(SECRET);
    expect(discoverProviderModels).toHaveBeenCalledWith({
      default_base_url: `${SERVER}/`,
      api_key: SECRET,
    });
    expect(screen.getByRole('heading', { name: 'Connect GPU server' })).toBeVisible();

    // What the server answered goes once the address or key it concerned changes.
    fireEvent.change(screen.getByLabelText('API key'), { target: { value: `${SECRET}-2` } });
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('saves nothing, and spends no sign-in, when the server fails the check', async () => {
    const settle = signsInAtOkta();
    vi.mocked(probeProviderDefinition).mockRejectedValueOnce(
      new APIError(
        'BAD_REQUEST',
        `Provider probe failed with HTTP 401. Provider said: ${SECRET}`,
        400,
      ),
    );
    renderModal();
    // Confirmed already: nothing to sign in to first.
    expect(screen.queryByRole('button', { name: 'Confirm with Okta' })).toBeNull();
    fillServer({ key: SECRET });
    await findModels();
    choose('Qwen/Qwen3-8B');
    // A fresh single sign-on confirms instead of the password.
    expect(screen.queryByLabelText('Your password')).toBeNull();
    expect(screen.getByText('Identity confirmed. You can continue.')).toBeVisible();

    connect();

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent(
      'Checking the server with Qwen/Qwen3-8B failed, so nothing was saved. ' +
        'Provider probe failed with HTTP 401. Provider said: ••••',
    );
    expect(alert).not.toHaveTextContent(SECRET);
    expect(toast.error).toHaveBeenCalledWith(expect.stringContaining('so nothing was saved'));
    expect(probeProviderDefinition).toHaveBeenCalledWith({
      default_base_url: SERVER,
      api_key: SECRET,
      probe_model_id: 'Qwen/Qwen3-8B',
    });
    expect(createProviderDefinition).not.toHaveBeenCalled();
    expect(createProviderRouteModel).not.toHaveBeenCalled();
    expect(settle).not.toHaveBeenCalled();
    expect(screen.getByRole('checkbox', { name: /^Qwen\/Qwen3-8B/ })).toBeChecked();
  });

  it('saves no model when the server cannot be added, and says why beside Connect', async () => {
    vi.mocked(createProviderDefinition).mockRejectedValueOnce(
      new APIError(
        'BAD_REQUEST',
        `Provider probe failed with HTTP 404. Provider said: ${SECRET}`,
        400,
      ),
    );
    renderModal();
    fillServer({ key: SECRET });
    await findModels();
    choose('Qwen/Qwen3-8B');
    confirmWithPassword();

    connect();

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('Provider probe failed with HTTP 404. Provider said: ••••');
    expect(alert).not.toHaveTextContent(SECRET);
    // Beside the button, however long the list above it, and as a toast.
    expect(alert.parentElement).toContainElement(screen.getByRole('button', { name: 'Connect' }));
    expect(toast.error).toHaveBeenCalledWith(
      'Provider probe failed with HTTP 404. Provider said: ••••',
    );
    expect(createProviderRouteModel).not.toHaveBeenCalled();
    expect(screen.getByRole('checkbox', { name: /^Qwen\/Qwen3-8B/ })).toBeChecked();
  });

  it('says which models were not saved, saves the others, and masks the key', async () => {
    vi.mocked(createProviderRouteCandidate).mockRejectedValueOnce(
      new APIError('BAD_REQUEST', `Provider verification failed: HTTP 404 for ${SECRET}`, 400),
    );
    const { onConnected } = renderModal();
    fillServer({ key: SECRET });
    await findModels();
    choose('glm-4.6');
    choose('Qwen/Qwen3-8B');
    sizeGlm();
    confirmWithPassword();

    connect();

    expect(await screen.findByRole('heading', { name: 'GPU server added' })).toBeVisible();
    // The first chosen model in the server's list probes it, whatever order they were chosen in.
    expect(vi.mocked(probeProviderDefinition).mock.calls[0][0].probe_model_id).toBe(
      'Qwen/Qwen3-8B',
    );
    expect(vi.mocked(createProviderDefinition).mock.calls[0][0].probe_model_id).toBe(
      'Qwen/Qwen3-8B',
    );
    expect(createProviderRouteModel).toHaveBeenCalledTimes(1);
    const results = await connectionResults();
    expect(results.getByText(/was not saved/)).toHaveTextContent(
      'glm-4.6 was not saved: Provider verification failed: HTTP 404 for ••••',
    );
    expect(screen.getByRole('region', { name: 'Connection results' })).not.toHaveTextContent(
      SECRET,
    );
    expect(results.getByRole('link', { name: 'Routing → Routes' })).toBeVisible();
    expect(onConnected).toHaveBeenCalledTimes(1);
    expect(toast.error).toHaveBeenCalledWith('GPU server added; 1 of 2 models were not saved');
  });

  it('tries a model again on its own, as a server still loading it may need', async () => {
    vi.mocked(createProviderRouteCandidate).mockRejectedValueOnce(
      new APIError('BAD_REQUEST', 'Provider verification failed: the model is loading', 400),
    );
    const { onConnected } = renderModal();
    fillServer();
    await findModels();
    choose('Qwen/Qwen3-8B');
    choose('glm-4.6');
    sizeGlm();
    confirmWithPassword();
    connect();

    const results = await connectionResults();
    expect(screen.getByRole('heading', { name: 'GPU server added' })).toHaveFocus();
    const again = results.getByRole('button', { name: 'Try again' });
    again.focus();
    fireEvent.click(again);

    await waitFor(() =>
      expect(results.getByText(/^Added a route to/)).toHaveTextContent('Added a route to glm-4.6'),
    );
    // Its button is gone: focus is on the line that says what became of it.
    await waitFor(() => expect(results.getByText(/^Added a route to/)).toHaveFocus());
    expect(screen.getByRole('heading', { name: 'GPU server connected' })).toBeVisible();
    expect(screen.getByRole('status')).toHaveTextContent('Saved glm-4.6.');
    // That model alone was sent again, as Connect sent it: with no confirmation.
    const calls = vi.mocked(createProviderRouteCandidate).mock.calls;
    expect(calls).toHaveLength(2);
    expect(calls[1]).toEqual(calls[0]);
    expect(calls[1][1]).not.toHaveProperty('password');
    expect(createProviderRouteModel).toHaveBeenCalledTimes(1);
    expect(createProviderDefinition).toHaveBeenCalledTimes(1);
    // The page behind reads the new route too.
    await waitFor(() => expect(onConnected).toHaveBeenCalledTimes(2));
    expect(results.queryByRole('button', { name: 'Try again' })).toBeNull();
  });

  it.each([
    ['the password', () => {}, 'admin-password'],
    [
      'a code',
      () => {
        twoFactor.status = { enabled: true };
      },
      '',
    ],
    ['a single sign-on', () => signsInAtOkta(), ''],
  ])(
    'never sends a model with %s that confirmed the provider, even when the gateway asks',
    async (_, confirmsWith, sent) => {
      confirmsWith();
      vi.mocked(createProviderRouteModel).mockRejectedValueOnce(
        new APIError('ADMIN_CONFIRMATION_REQUIRED', ASKS_TO_CONFIRM, 403),
      );
      renderModal();
      fillServer();
      await findModels();
      choose('Qwen/Qwen3-8B');
      choose('glm-4.6');
      sizeGlm();
      if (sent) confirmWithPassword();

      connect();

      expect(await screen.findByRole('heading', { name: 'GPU server added' })).toBeVisible();
      expect(vi.mocked(createProviderDefinition).mock.calls[0][0]).toMatchObject({
        password: sent,
      });
      // The sign-in, if one confirmed, was spent on the provider alone.
      if (adminSso.current) expect(adminSso.current.settle).toHaveBeenCalledTimes(1);
      // Each model was sent once, with no confirmation.
      const models = vi.mocked(createProviderRouteModel).mock.calls;
      expect(models).toHaveLength(1);
      expect(models[0][0]).not.toHaveProperty('password');
      expect(vi.mocked(createProviderRouteCandidate).mock.calls[0][1]).not.toHaveProperty(
        'password',
      );
      const results = await connectionResults();
      expect(results.getByText(/was not saved/)).toHaveTextContent(
        `qwen3-8b was not saved: ${ASKS_TO_CONFIRM} It needs a confirmation of its own: add it ` +
          'under Routing → Routes, which asks for one.',
      );
      expect(results.queryByRole('button', { name: 'Try again' })).toBeNull();
      expect(results.getByText(/^Added a route to/)).toHaveTextContent('Added a route to glm-4.6');
    },
  );

  it('offers no Try again for a model the gateway has already', async () => {
    vi.mocked(createProviderRouteModel).mockRejectedValueOnce(
      new APIError('UNKNOWN_ERROR', 'Model already exists: qwen3-8b', 409),
    );
    renderModal();
    fillServer();
    await findModels();
    choose('Qwen/Qwen3-8B');
    confirmWithPassword();

    connect();

    const results = await connectionResults();
    expect(results.getByText(/was not saved/)).toHaveTextContent(
      'qwen3-8b was not saved: Model already exists: qwen3-8b',
    );
    // An alias, or a model created meanwhile: another try cannot save it.
    expect(results.queryByRole('button', { name: 'Try again' })).toBeNull();
  });

  it('moves focus to the line when Try again ends in a request to confirm', async () => {
    const loading = () =>
      new APIError('BAD_REQUEST', 'Provider verification failed: the model is loading', 400);
    vi.mocked(createProviderRouteModel).mockRejectedValueOnce(loading());
    vi.mocked(createProviderRouteCandidate)
      .mockRejectedValueOnce(loading())
      .mockRejectedValueOnce(new APIError('ADMIN_CONFIRMATION_REQUIRED', ASKS_TO_CONFIRM, 403));
    renderModal();
    fillServer();
    await findModels();
    choose('Qwen/Qwen3-8B');
    choose('glm-4.6');
    sizeGlm();
    confirmWithPassword();
    connect();

    const results = await connectionResults();
    const again = results.getAllByRole('button', { name: 'Try again' })[1];
    again.focus();
    fireEvent.click(again);

    const line = (await results.findByText(/It needs a confirmation/)).closest('li');
    await waitFor(() => expect(line).toHaveFocus());
    expect(within(line as HTMLElement).queryByRole('button')).toBeNull();
    expect(vi.mocked(createProviderRouteCandidate).mock.calls[1][1]).not.toHaveProperty('password');
    // Shift+Tab is the browser's to move from there, to the Try again above:
    // the dialog wraps it round only past its first control.
    fireEvent.keyDown(line as HTMLElement, { key: 'Tab', shiftKey: true });
    expect(line).toHaveFocus();
  });

  it('keeps focus on Try again when the model fails again', async () => {
    const loading = () =>
      new APIError('BAD_REQUEST', 'Provider verification failed: the model is loading', 400);
    vi.mocked(createProviderRouteModel)
      .mockRejectedValueOnce(loading())
      .mockRejectedValueOnce(loading());
    renderModal();
    fillServer();
    await findModels();
    choose('Qwen/Qwen3-8B');
    confirmWithPassword();
    connect();

    const results = await connectionResults();
    const again = results.getByRole('button', { name: 'Try again' });
    again.focus();
    fireEvent.click(again);

    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent('Saving qwen3-8b failed again.'),
    );
    // A model still loading may need several tries: the next is one Enter away.
    expect(results.getByRole('button', { name: 'Try again' })).toHaveFocus();
  });

  it('refuses two models under one gateway model ID', async () => {
    renderModal();
    fillServer();
    await findModels();
    choose('Qwen/Qwen3-8B');
    choose('glm-4.6');

    fireEvent.change(screen.getByLabelText('Gateway model ID for glm-4.6'), {
      target: { value: 'qwen3-8b' },
    });

    expect(screen.getAllByText('Two models cannot share a gateway model ID.')).toHaveLength(2);
    expect(screen.getByRole('button', { name: 'Connect' })).toBeDisabled();
  });

  it('points each model problem at the field it concerns', async () => {
    renderModal();
    fillServer();
    await findModels();
    choose('Qwen/Qwen3-8B');
    const id = screen.getByLabelText('Gateway model ID for Qwen/Qwen3-8B');
    const context = screen.getByLabelText('Context length for Qwen/Qwen3-8B');
    const output = screen.getByLabelText('Max output for Qwen/Qwen3-8B');

    // More output than the 32768-token context the server reported.
    fireEvent.change(output, { target: { value: '65536' } });
    expect(output).toHaveAttribute('aria-invalid', 'true');
    expect(output).toHaveAccessibleDescription(
      'Max output cannot be larger than the context length.',
    );
    expect(context).not.toHaveAttribute('aria-invalid');
    expect(id).not.toHaveAttribute('aria-invalid');
    expect(screen.getByRole('button', { name: 'Connect' })).toBeDisabled();

    fireEvent.change(output, { target: { value: '8192' } });
    fireEvent.change(context, { target: { value: '' } });
    expect(context).toHaveAttribute('aria-invalid', 'true');
    expect(context).toHaveAccessibleDescription(/^Enter the context length in tokens\./);
    expect(output).not.toHaveAttribute('aria-invalid');

    fireEvent.change(context, { target: { value: '32768' } });
    // Longer than the gateway keeps.
    fireEvent.change(id, { target: { value: 'q'.repeat(256) } });
    expect(id).toHaveAttribute('aria-invalid', 'true');
    expect(id).toHaveAccessibleDescription('A gateway model ID has at most 255 characters.');
    fireEvent.change(id, { target: { value: 'auto-gpu' } });
    expect(id).toHaveAccessibleDescription(
      'auto and IDs that start with auto- are reserved for auto models.',
    );
    expect(screen.getByRole('button', { name: 'Connect' })).toBeDisabled();

    fireEvent.change(id, { target: { value: 'qwen3-8b' } });
    expect(id).not.toHaveAttribute('aria-invalid');
    expect(screen.getByRole('button', { name: 'Connect' })).toBeEnabled();
  });

  it("keeps each model's choices through Back", async () => {
    renderModal();
    fillServer();
    await findModels();
    choose('Qwen/Qwen3-8B');
    fireEvent.change(screen.getByLabelText('Gateway model ID for Qwen/Qwen3-8B'), {
      target: { value: 'qwen3-8b-lab' },
    });
    fireEvent.change(screen.getByLabelText('Context length for Qwen/Qwen3-8B'), {
      target: { value: '16384' },
    });
    fireEvent.change(screen.getByLabelText('Max output for Qwen/Qwen3-8B'), {
      target: { value: '4096' },
    });
    fireEvent.click(screen.getByLabelText('Tool calls for Qwen/Qwen3-8B'));
    fireEvent.click(screen.getByLabelText('Image input for Qwen/Qwen3-8B'));

    fireEvent.click(screen.getByRole('button', { name: 'Back' }));
    expect(screen.getByRole('heading', { name: 'Connect GPU server' })).toHaveFocus();
    // The same server, however the gateway writes it.
    vi.mocked(discoverProviderModels).mockResolvedValueOnce({
      base_url: `${SERVER}/`,
      models: [QWEN, GLM],
      truncated: false,
    });
    await findModels();

    expect(discoverProviderModels).toHaveBeenCalledTimes(2);
    expect(screen.getByRole('checkbox', { name: /^Qwen\/Qwen3-8B/ })).toBeChecked();
    expect(screen.getByLabelText('Gateway model ID for Qwen/Qwen3-8B')).toHaveValue('qwen3-8b-lab');
    expect(screen.getByLabelText('Context length for Qwen/Qwen3-8B')).toHaveValue('16384');
    expect(screen.getByLabelText('Max output for Qwen/Qwen3-8B')).toHaveValue('4096');
    expect(screen.getByLabelText('Tool calls for Qwen/Qwen3-8B')).toBeChecked();
    expect(screen.getByLabelText('Image input for Qwen/Qwen3-8B')).toBeChecked();
    expect(screen.getByRole('checkbox', { name: /^glm-4\.6/ })).not.toBeChecked();
  });

  it('keeps no choice for another server, whose models run with their own windows', async () => {
    renderModal();
    fillServer();
    await findModels();
    choose('Qwen/Qwen3-8B');
    fireEvent.change(screen.getByLabelText('Max output for Qwen/Qwen3-8B'), {
      target: { value: '16384' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Back' }));

    // Another engine on the same machine, serving the model with a smaller window.
    const other = 'http://10.0.0.5:8001/v1';
    vi.mocked(discoverProviderModels).mockResolvedValueOnce({
      base_url: other,
      models: [{ ...QWEN, context_length: 4096 }, GLM],
      truncated: false,
    });
    fireEvent.change(screen.getByLabelText('Base URL'), { target: { value: other } });
    await findModels();

    expect(screen.getByRole('checkbox', { name: /^Qwen\/Qwen3-8B/ })).not.toBeChecked();
    choose('Qwen/Qwen3-8B');
    expect(screen.getByLabelText('Context length for Qwen/Qwen3-8B')).toHaveValue('4096');
    expect(screen.getByLabelText('Max output for Qwen/Qwen3-8B')).toHaveValue('4096');
  });

  it('forgets the password on Back, as its field does', async () => {
    renderModal();
    fillServer();
    await findModels();
    choose('Qwen/Qwen3-8B');
    confirmWithPassword();

    fireEvent.click(screen.getByRole('button', { name: 'Back' }));
    await findModels();
    expect(screen.getByLabelText('Your password')).toHaveValue('');
    connect();

    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Enter your password to connect this server.',
    );
    expect(probeProviderDefinition).not.toHaveBeenCalled();
    expect(createProviderDefinition).not.toHaveBeenCalled();
  });

  it('holds Connect while it runs, says what it does, and adds the server once', async () => {
    let finish!: (value: ProviderDefinitionItem) => void;
    vi.mocked(createProviderDefinition).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    let saved!: (value: ProviderRoute) => void;
    vi.mocked(createProviderRouteModel).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          saved = resolve;
        }),
    );
    renderModal();
    fillServer();
    await findModels();
    choose('Qwen/Qwen3-8B');
    confirmWithPassword();

    connect();
    const status = screen.getByRole('status');
    expect(status).toHaveAttribute('aria-live', 'polite');
    expect(status).toHaveTextContent('Checking the server…');
    const connecting = screen.getByRole('button', { name: 'Connecting…' });
    expect(connecting).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Back' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Cancel' })).toBeDisabled();
    fireEvent.click(connecting);
    await waitFor(() => expect(status).toHaveTextContent('Adding the provider…'));

    finish(LAB_GPU);
    await waitFor(() => expect(status).toHaveTextContent('Saving model 1 of 1: qwen3-8b…'));
    saved({} as ProviderRoute);
    await screen.findByRole('heading', { name: 'GPU server connected' });
    expect(createProviderDefinition).toHaveBeenCalledTimes(1);
    expect(createProviderRouteModel).toHaveBeenCalledTimes(1);
  });

  it('does not hold Close while the page behind reads the server again', async () => {
    let fail!: (reason: unknown) => void;
    const onConnected = vi.fn(
      () =>
        new Promise<void>((_, reject) => {
          fail = reject;
        }),
    );
    const { onClose } = renderModal({ onConnected });
    fillServer();
    await findModels();
    choose('Qwen/Qwen3-8B');
    confirmWithPassword();
    connect();

    await screen.findByRole('heading', { name: 'GPU server connected' });
    expect(onConnected).toHaveBeenCalledTimes(1);
    const close = screen.getByRole('button', { name: 'Close' });
    await waitFor(() => expect(close).toBeEnabled());
    fireEvent.click(close);
    expect(onClose).toHaveBeenCalledTimes(1);

    // The server is saved whatever the page answers; a failure says so.
    fail(new Error('Failed to load providers'));
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(
        'The server is saved, but this page could not read it again: Failed to load providers',
      ),
    );
  });

  it('asks an account that signs in elsewhere to confirm before anything is typed', async () => {
    signsInAtOkta(false);
    renderModal();

    // The sign-in leaves this page: offered before the fields are filled.
    expect(
      screen.getByText('Confirm with Okta first, then connect the server within five minutes.'),
    ).toBeVisible();
    expect(screen.getByRole('button', { name: 'Confirm with Okta' })).toBeVisible();
    fillServer();
    await findModels();
    choose('Qwen/Qwen3-8B');

    const connectButton = screen.getByRole('button', { name: 'Connect' });
    expect(connectButton).toBeDisabled();
    expect(connectButton).toHaveAccessibleDescription('Connect waits for your sign-in at Okta.');
    fireEvent.submit(connectButton.closest('form') as HTMLFormElement);
    expect(probeProviderDefinition).not.toHaveBeenCalled();
    expect(createProviderDefinition).not.toHaveBeenCalled();
  });

  it('offers no sign-in while the models save, once the provider has spent it', async () => {
    const settle = signsInAtOkta();
    // Spending the sign-in ends it, as the page's own spend does.
    settle.mockImplementation(() => {
      if (adminSso.current) adminSso.current.confirmed = false;
    });
    let finish = () => {};
    vi.mocked(createProviderRouteModel).mockReturnValueOnce(
      new Promise((resolve) => {
        finish = () => resolve({} as ProviderRoute);
      }),
    );
    renderModal();
    fillServer();
    await findModels();
    choose('Qwen/Qwen3-8B');

    connect();

    // The provider is added, and the model's save is under way.
    await waitFor(() => expect(createProviderRouteModel).toHaveBeenCalledTimes(1));
    expect(settle).toHaveBeenCalledTimes(1);
    // Leaving for a sign-in now would leave the models unsaved.
    expect(screen.queryByRole('button', { name: 'Confirm with Okta' })).toBeNull();
    expect(screen.queryByText(/Sign in there again/)).toBeNull();
    expect(screen.queryByText(/Connect waits for your sign-in/)).toBeNull();
    expect(screen.getByRole('button', { name: 'Connecting…' })).not.toHaveAttribute(
      'aria-describedby',
    );

    finish();
    expect(await screen.findByRole('heading', { name: 'GPU server connected' })).toBeVisible();
  });

  it('closes from the models step with Cancel, saving nothing', async () => {
    const { onClose } = renderModal();
    fillServer();
    await findModels();

    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));

    expect(onClose).toHaveBeenCalledTimes(1);
    expect(createProviderDefinition).not.toHaveBeenCalled();
  });

  describe('step 1', () => {
    it.each([
      ['10.0.0.5:8000/v1', /^Start the Base URL with http:\/\/ or https:\/\/\./],
      [`${SERVER}#models`, /^A Base URL cannot include a query or fragment/],
    ])('refuses the Base URL %s before asking the server', (url, problem) => {
      renderModal();
      fillServer({ baseUrl: url });

      fireEvent.click(screen.getByRole('button', { name: 'Find models' }));

      const field = screen.getByLabelText('Base URL');
      expect(field).toHaveAttribute('aria-invalid', 'true');
      expect(field).toHaveAccessibleDescription(problem);
      expect(field).toHaveFocus();
      expect(discoverProviderModels).not.toHaveBeenCalled();
      expect(listProviderRoutes).not.toHaveBeenCalled();

      // Gone as soon as the field is edited.
      fireEvent.change(field, { target: { value: SERVER } });
      expect(field).not.toHaveAttribute('aria-invalid');
      expect(field).not.toHaveAccessibleDescription(problem);
    });

    it('refuses a slug a listed provider uses, naming it', async () => {
      renderModal({ providers: [{ ...LAB_GPU, default_base_url: OTHER_GPU.default_base_url }] });
      fillServer();

      fireEvent.click(screen.getByRole('button', { name: 'Find models' }));

      const slug = screen.getByLabelText('Slug');
      expect(slug).toHaveAttribute('aria-invalid', 'true');
      expect(slug).toHaveAccessibleDescription(
        'Lab GPU 1 already uses the slug lab_gpu_1. Choose another.',
      );
      expect(slug).toHaveFocus();
      expect(discoverProviderModels).not.toHaveBeenCalled();

      fireEvent.change(slug, { target: { value: 'lab_gpu_2' } });
      expect(slug).not.toHaveAttribute('aria-invalid');
      await findModels();
    });

    it('refuses a server a listed provider connects already, naming it', () => {
      renderModal({ providers: [OTHER_GPU] });
      // The same server, however it is written.
      fillServer({ baseUrl: 'HTTP://10.0.0.9:8000/v1/' });

      fireEvent.click(screen.getByRole('button', { name: 'Find models' }));

      const field = screen.getByLabelText('Base URL');
      expect(field).toHaveAccessibleDescription(
        /^Other GPU \(other_gpu\) already connects to this Base URL\. Add more of that server's models under Routing → Routes, with the provider other_gpu\./,
      );
      expect(discoverProviderModels).not.toHaveBeenCalled();
    });

    it('refuses a server the gateway reads as one a listed provider connects', async () => {
      vi.mocked(discoverProviderModels).mockResolvedValueOnce({
        base_url: OTHER_GPU.default_base_url,
        models: [QWEN],
        truncated: false,
      });
      renderModal({ providers: [OTHER_GPU] });
      fillServer();

      fireEvent.click(screen.getByRole('button', { name: 'Find models' }));

      const field = screen.getByLabelText('Base URL');
      await waitFor(() => expect(field).toHaveAttribute('aria-invalid', 'true'));
      expect(field).toHaveAccessibleDescription(/^Other GPU \(other_gpu\) already connects/);
      await waitFor(() => expect(field).toHaveFocus());
      expect(screen.queryByRole('heading', { name: 'Choose models to serve' })).toBeNull();
    });

    it('refuses a server name longer than the gateway keeps', () => {
      renderModal();
      fillServer({ name: 'x'.repeat(121) });

      fireEvent.click(screen.getByRole('button', { name: 'Find models' }));

      const name = screen.getByLabelText('Server name');
      expect(name).toHaveAccessibleDescription('A server name has at most 120 characters.');
      expect(name).toHaveFocus();
      expect(discoverProviderModels).not.toHaveBeenCalled();
    });

    it('keeps the underscore a slug is typed with', () => {
      renderModal();
      const slug = screen.getByLabelText('Slug');
      // Made from the name, a slug has no separator at either end.
      fireEvent.change(screen.getByLabelText('Server name'), { target: { value: 'Lab GPU!' } });
      expect(slug).toHaveValue('lab_gpu');

      fireEvent.change(slug, { target: { value: 'lab_' } });
      expect(slug).toHaveValue('lab_');
      fireEvent.change(slug, { target: { value: 'lab_GPU' } });
      expect(slug).toHaveValue('lab_gpu');
      // Typed, it no longer follows the name.
      fireEvent.change(screen.getByLabelText('Server name'), { target: { value: 'Other' } });
      expect(slug).toHaveValue('lab_gpu');
    });
  });

  describe('as a dialog', () => {
    it('takes focus when it opens, moves it with each step, and gives it back on Escape', async () => {
      render(<WithOpener />);
      const opener = screen.getByRole('button', { name: 'Connect GPU server' });
      opener.focus();
      fireEvent.click(opener);

      const dialog = screen.getByRole('dialog', { name: 'Connect GPU server' });
      expect(dialog).toHaveAttribute('aria-modal', 'true');
      expect(screen.getByLabelText('Server name')).toHaveFocus();

      fillServer();
      await findModels();
      // Each step's heading names the dialog and takes focus.
      expect(screen.getByRole('dialog', { name: 'Choose models to serve' })).toBe(dialog);
      expect(screen.getByRole('heading', { name: 'Choose models to serve' })).toHaveFocus();

      fireEvent.keyDown(screen.getByRole('heading', { name: 'Choose models to serve' }), {
        key: 'Escape',
      });
      expect(screen.queryByRole('dialog')).toBeNull();
      expect(opener).toHaveFocus();
    });

    it('stays open on Escape while the server is asked', async () => {
      let answer!: (value: DiscoverProviderModelsResponse) => void;
      vi.mocked(discoverProviderModels).mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            answer = resolve;
          }),
      );
      const { onClose } = renderModal();
      fillServer();
      fireEvent.click(screen.getByRole('button', { name: 'Find models' }));

      fireEvent.keyDown(window, { key: 'Escape' });
      expect(onClose).not.toHaveBeenCalled();

      answer({ base_url: SERVER, models: [QWEN], truncated: false });
      await stepOpens('Choose models to serve');
      fireEvent.keyDown(window, { key: 'Escape' });
      expect(onClose).toHaveBeenCalledTimes(1);
    });

    it('keeps Tab inside it', () => {
      renderModal();
      const name = screen.getByLabelText('Server name');
      // Find models waits for the fields, so Cancel is the last control.
      const cancel = screen.getByRole('button', { name: 'Cancel' });

      cancel.focus();
      fireEvent.keyDown(cancel, { key: 'Tab' });
      expect(name).toHaveFocus();

      fireEvent.keyDown(name, { key: 'Tab', shiftKey: true });
      expect(cancel).toHaveFocus();
    });

    it('leaves the keys to a dialog drawn over it', () => {
      const { onClose } = renderModal();
      const onCancel = vi.fn();
      render(
        <ConfirmDialog
          title="Enter a code"
          confirmLabel="Verify"
          onConfirm={() => {}}
          onCancel={onCancel}
        >
          A code from your authenticator app.
        </ConfirmDialog>,
      );
      // Focus on neither, as after a click on the backdrop.
      (document.activeElement as HTMLElement).blur();

      const gpuDialog = screen.getByRole('dialog', { name: 'Connect GPU server' });
      const confirmDialog = screen.getByRole('dialog', { name: 'Enter a code' });
      fireEvent.keyDown(document.body, { key: 'Tab' });
      expect(gpuDialog.contains(document.activeElement)).toBe(false);
      expect(confirmDialog.contains(document.activeElement)).toBe(true);
      fireEvent.keyDown(document.body, { key: 'Escape' });
      expect(onCancel).toHaveBeenCalledTimes(1);
      expect(onClose).not.toHaveBeenCalled();
    });

    it('starts from nothing again when it opens again', async () => {
      render(<WithOpener />);
      const opener = screen.getByRole('button', { name: 'Connect GPU server' });
      fireEvent.click(opener);
      fillServer({ key: SECRET });
      await findModels();
      choose('Qwen/Qwen3-8B');
      fireEvent.change(screen.getByLabelText('Gateway model ID for Qwen/Qwen3-8B'), {
        target: { value: 'qwen3-8b-lab' },
      });
      confirmWithPassword();
      fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
      expect(screen.queryByRole('dialog')).toBeNull();

      fireEvent.click(opener);
      expect(screen.getByRole('heading', { name: 'Connect GPU server' })).toBeVisible();
      for (const field of ['Server name', 'Slug', 'Base URL', 'API key']) {
        expect(screen.getByLabelText(field)).toHaveValue('');
      }
      fillServer();
      await findModels();
      expect(screen.getByRole('checkbox', { name: /^Qwen\/Qwen3-8B/ })).not.toBeChecked();
      choose('Qwen/Qwen3-8B');
      expect(screen.getByLabelText('Gateway model ID for Qwen/Qwen3-8B')).toHaveValue('qwen3-8b');
      expect(screen.getByLabelText('Your password')).toHaveValue('');
      connect();
      expect(await screen.findByRole('alert')).toHaveTextContent(
        'Enter your password to connect this server.',
      );
      expect(probeProviderDefinition).not.toHaveBeenCalled();
    });
  });
});
