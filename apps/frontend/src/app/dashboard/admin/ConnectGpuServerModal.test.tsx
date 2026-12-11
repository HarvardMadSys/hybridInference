// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ConnectGpuServerModal, suggestedModelId } from './ConnectGpuServerModal';

vi.mock('@/lib/api/admin', () => ({
  createProviderDefinition: vi.fn(),
  createProviderRouteCandidate: vi.fn(),
  createProviderRouteModel: vi.fn(),
  discoverProviderModels: vi.fn(),
  listProviderRoutes: vi.fn(),
}));

vi.mock('react-hot-toast', () => ({
  default: {
    error: vi.fn(),
    success: vi.fn(),
  },
}));

import toast from 'react-hot-toast';
import {
  createProviderDefinition,
  createProviderRouteCandidate,
  createProviderRouteModel,
  discoverProviderModels,
  listProviderRoutes,
} from '@/lib/api/admin';
import type { ProviderDefinitionItem, ProviderRoute } from '@/lib/api/admin';
import { APIError } from '@/lib/utils/errors';

const SECRET = 'typed-gpu-server-key';
const SERVER = 'http://10.0.0.5:8000/v1';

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

function renderModal() {
  const onClose = vi.fn();
  const onConnected = vi.fn().mockResolvedValue(undefined);
  render(<ConnectGpuServerModal open onClose={onClose} onConnected={onConnected} />);
  return { onClose, onConnected };
}

function fillServer({ key = '' }: { key?: string } = {}) {
  fireEvent.change(screen.getByLabelText('Server name'), { target: { value: 'Lab GPU 1' } });
  fireEvent.change(screen.getByLabelText('Base URL'), { target: { value: `${SERVER}/` } });
  if (key) fireEvent.change(screen.getByLabelText('API key'), { target: { value: key } });
}

async function findModels() {
  fireEvent.click(screen.getByRole('button', { name: 'Find models' }));
  await screen.findByRole('heading', { name: 'Choose models to serve' });
}

function choose(servedId: string) {
  fireEvent.click(screen.getByRole('checkbox', { name: new RegExp(`^${servedId}`) }));
}

function confirmWithPassword() {
  fireEvent.change(screen.getByLabelText('Your password'), {
    target: { value: 'admin-password' },
  });
}

describe('suggestedModelId', () => {
  it.each([
    ['Qwen/Qwen3-8B', 'qwen3-8b'],
    ['/models/Qwen3-8B/', 'qwen3-8b'],
    ['llama3.1:8b', 'llama3.1-8b'],
    ['meta-llama/Llama-3.1-8B-Instruct', 'llama-3.1-8b-instruct'],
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
    vi.mocked(createProviderDefinition).mockResolvedValue(LAB_GPU);
    vi.mocked(createProviderRouteModel).mockResolvedValue({} as ProviderRoute);
    vi.mocked(createProviderRouteCandidate).mockResolvedValue({} as ProviderRoute);
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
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
    expect(createProviderDefinition).not.toHaveBeenCalled();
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
    // The context window the server reported; the output cap defaults below it.
    expect(screen.getByLabelText('Context length for Qwen/Qwen3-8B')).toHaveValue('32768');
    expect(screen.getByLabelText('Max output for Qwen/Qwen3-8B')).toHaveValue('8192');
    expect(screen.getByText(/for administrators only until you open it to users/)).toBeVisible();
  });

  it('adds the server, then a new model and a route to a model that exists', async () => {
    const { onConnected } = renderModal();
    fillServer();
    await findModels();
    choose('Qwen/Qwen3-8B');
    choose('glm-4.6');

    // glm-4.6 exists, so it gets a route; the server reports no context window for it.
    expect(screen.getByText('Enter the context length in tokens.')).toBeVisible();
    expect(screen.getByRole('button', { name: 'Connect' })).toBeDisabled();
    fireEvent.change(screen.getByLabelText('Context length for glm-4.6'), {
      target: { value: '131072' },
    });
    fireEvent.change(screen.getByLabelText('Max output for glm-4.6'), {
      target: { value: '16384' },
    });
    expect(screen.getByText(/Adds a route to the existing model/)).toBeVisible();

    // Its Base URL receives requests: the administrator's password confirms it.
    fireEvent.click(screen.getByRole('button', { name: 'Connect' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Enter your password to connect this server.',
    );
    expect(createProviderDefinition).not.toHaveBeenCalled();

    confirmWithPassword();
    fireEvent.click(screen.getByRole('button', { name: 'Connect' }));
    expect(await screen.findByRole('heading', { name: 'GPU server connected' })).toBeVisible();

    expect(vi.mocked(createProviderDefinition).mock.calls).toEqual([
      [
        {
          provider: 'lab_gpu_1',
          display_name: 'Lab GPU 1',
          adapter_kind: 'openai_compat',
          // As the gateway validated it, without the trailing slash.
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
    const results = screen.getByRole('region', { name: 'Connection results' });
    expect(within(results).getByText(/^Created/)).toHaveTextContent('Created qwen3-8b');
    expect(within(results).getByText(/^Added a route to/)).toHaveTextContent(
      'Added a route to glm-4.6',
    );
    expect(within(results).getByRole('link', { name: 'Routing → Models' })).toBeVisible();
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
  });

  it('saves no model when the server cannot be added, and keeps the choices', async () => {
    vi.mocked(createProviderDefinition).mockRejectedValueOnce(
      new APIError('BAD_REQUEST', 'Provider probe failed with HTTP 404.', 400),
    );
    renderModal();
    fillServer();
    await findModels();
    choose('Qwen/Qwen3-8B');
    confirmWithPassword();

    fireEvent.click(screen.getByRole('button', { name: 'Connect' }));

    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Provider probe failed with HTTP 404.',
    );
    expect(createProviderRouteModel).not.toHaveBeenCalled();
    expect(screen.getByRole('checkbox', { name: /^Qwen\/Qwen3-8B/ })).toBeChecked();
  });

  it('says which models were not saved, and saves the others', async () => {
    vi.mocked(createProviderRouteCandidate).mockRejectedValueOnce(
      new APIError('BAD_REQUEST', 'Provider verification failed: HTTP 404', 400),
    );
    const { onConnected } = renderModal();
    fillServer();
    await findModels();
    choose('glm-4.6');
    choose('Qwen/Qwen3-8B');
    fireEvent.change(screen.getByLabelText('Context length for glm-4.6'), {
      target: { value: '8192' },
    });
    fireEvent.change(screen.getByLabelText('Max output for glm-4.6'), {
      target: { value: '4096' },
    });
    confirmWithPassword();

    fireEvent.click(screen.getByRole('button', { name: 'Connect' }));

    expect(await screen.findByRole('heading', { name: 'GPU server added' })).toBeVisible();
    // The first chosen model in the server's list probes it, whatever order they were chosen in.
    expect(vi.mocked(createProviderDefinition).mock.calls[0][0].probe_model_id).toBe(
      'Qwen/Qwen3-8B',
    );
    expect(createProviderRouteModel).toHaveBeenCalledTimes(1);
    const results = screen.getByRole('region', { name: 'Connection results' });
    expect(within(results).getByText(/was not saved/)).toHaveTextContent(
      'glm-4.6 was not saved: Provider verification failed: HTTP 404',
    );
    expect(within(results).getByRole('link', { name: 'Routing → Routes' })).toBeVisible();
    expect(onConnected).toHaveBeenCalledTimes(1);
    expect(toast.error).toHaveBeenCalledWith('GPU server added; 1 of 2 models were not saved');
  });

  it('saves a model the gateway asks to confirm again, with the password', async () => {
    vi.mocked(createProviderRouteModel).mockRejectedValueOnce(
      new APIError('ADMIN_CONFIRMATION_REQUIRED', 'Confirm creating this model.', 403),
    );
    renderModal();
    fillServer();
    await findModels();
    choose('Qwen/Qwen3-8B');
    confirmWithPassword();

    fireEvent.click(screen.getByRole('button', { name: 'Connect' }));

    expect(await screen.findByRole('heading', { name: 'GPU server connected' })).toBeVisible();
    const calls = vi.mocked(createProviderRouteModel).mock.calls;
    expect(calls).toHaveLength(2);
    expect(calls[0][0]).not.toHaveProperty('password');
    expect(calls[1][0]).toMatchObject({ model_id: 'qwen3-8b', password: 'admin-password' });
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

  it('holds Connect while the server is being added, and adds it once', async () => {
    let finish!: (value: ProviderDefinitionItem) => void;
    vi.mocked(createProviderDefinition).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    renderModal();
    fillServer();
    await findModels();
    choose('Qwen/Qwen3-8B');
    confirmWithPassword();

    fireEvent.click(screen.getByRole('button', { name: 'Connect' }));
    const connecting = screen.getByRole('button', { name: 'Connecting…' });
    expect(connecting).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Back' })).toBeDisabled();
    fireEvent.click(connecting);

    finish(LAB_GPU);
    await screen.findByRole('heading', { name: 'GPU server connected' });
    expect(createProviderDefinition).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(createProviderRouteModel).toHaveBeenCalledTimes(1));
  });
});
