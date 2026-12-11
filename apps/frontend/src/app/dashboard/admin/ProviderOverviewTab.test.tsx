// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ProviderOverviewTab, type ProviderRouting } from './ProviderOverviewTab';

vi.mock('@/lib/api/admin', () => ({
  createProviderDefinition: vi.fn(),
  deleteProviderDefinition: vi.fn(),
  listProviderDefinitions: vi.fn(),
  probeProviderDefinition: vi.fn(),
  updateProviderDefinition: vi.fn(),
}));

vi.mock('react-hot-toast', () => ({
  default: {
    error: vi.fn(),
    success: vi.fn(),
  },
}));

// Connect GPU server has tests of its own. A stand-in lists the providers the
// registry gives it and reports a server connected, as the dialog does.
vi.mock('./ConnectGpuServerModal', () => ({
  ConnectGpuServerModal: ({
    open,
    providers,
    onClose,
    onConnected,
  }: {
    open: boolean;
    providers: ProviderDefinitionItem[];
    onClose: () => void;
    onConnected: () => Promise<void>;
  }) =>
    open ? (
      <div role="dialog" aria-label="Connect GPU server">
        <ul aria-label="Listed providers">
          {providers.map((provider) => (
            <li key={provider.provider}>{provider.provider}</li>
          ))}
        </ul>
        <button type="button" onClick={() => void onConnected()}>
          Server connected
        </button>
        <button type="button" onClick={onClose}>
          Close
        </button>
      </div>
    ) : null,
}));

import toast from 'react-hot-toast';
import {
  createProviderDefinition,
  deleteProviderDefinition,
  listProviderDefinitions,
  probeProviderDefinition,
  updateProviderDefinition,
} from '@/lib/api/admin';
import type { ProviderDefinitionItem } from '@/lib/api/admin';
import { APIError } from '@/lib/utils/errors';

const SECRET = 'typed-provider-key-value';

const ACME: ProviderDefinitionItem = {
  provider: 'acme',
  display_name: 'Acme',
  adapter_kind: 'openai_compat',
  default_base_url: 'https://api.acme.test/v1',
  source: 'custom',
  status: 'active',
  keys_count: 2,
  models_count: 3,
  created_at: null,
  updated_at: null,
};

// A GPU server connected without a key: it serves without one.
const LAB_GPU: ProviderDefinitionItem = {
  ...ACME,
  provider: 'lab_gpu',
  display_name: 'Lab GPU',
  default_base_url: 'http://10.0.0.5:8000/v1',
  keys_count: 0,
  models_count: 2,
  serves_without_key: true,
};

const KEYLESS_TITLE =
  'Connected without a key: requests go without an Authorization header until a key is added.';

const PROBE_OK = {
  ok: true,
  streaming: true,
  first_event_ttft_ms: 120,
  first_content_ttft_ms: 180,
  preview: 'hello',
};

function confirmDialog(): HTMLElement {
  return screen.getByRole('dialog');
}

function clickInDialog(name: string) {
  fireEvent.click(within(confirmDialog()).getByRole('button', { name }));
}

describe('ProviderOverviewTab', () => {
  beforeEach(() => {
    vi.mocked(listProviderDefinitions).mockResolvedValue({
      adapter_kinds: ['openai_compat'],
      providers: [
        {
          provider: 'openrouter',
          display_name: 'OpenRouter',
          adapter_kind: 'openrouter',
          default_base_url: 'https://openrouter.ai/api/v1',
          source: 'built_in',
          status: 'active',
          keys_count: 1,
          models_count: 2,
          created_at: null,
          updated_at: null,
        },
        {
          provider: 'acme',
          display_name: 'Acme',
          adapter_kind: 'openai_compat',
          default_base_url: 'https://api.acme.test/v1',
          source: 'custom',
          status: 'active',
          keys_count: 2,
          models_count: 3,
          created_at: null,
          updated_at: null,
        },
      ],
    });
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    vi.unstubAllGlobals();
  });

  it('renders the registry table with usage summary and no source labels', async () => {
    render(<ProviderOverviewTab onManageKeys={vi.fn()} />);

    expect(await screen.findByText('OpenRouter')).toBeInTheDocument();
    expect(screen.getByText('Acme')).toBeInTheDocument();
    expect(screen.getByText('2 providers')).toBeInTheDocument();
    expect(screen.getByText('3 keys')).toBeInTheDocument();
    expect(screen.getByText('5 models')).toBeInTheDocument();
    expect(screen.queryByText('1 custom provider')).not.toBeInTheDocument();

    expect(screen.getByRole('columnheader', { name: 'Endpoint' })).toBeInTheDocument();
    expect(screen.getByRole('columnheader', { name: 'Resources' })).toBeInTheDocument();
    expect(screen.queryByRole('columnheader', { name: 'Source' })).not.toBeInTheDocument();
    expect(screen.getByRole('columnheader', { name: 'Actions' })).toBeInTheDocument();
    expect(screen.queryByText('Config')).not.toBeInTheDocument();
    expect(screen.queryByText('Custom')).not.toBeInTheDocument();
    // Every provider can be edited, built-in or custom.
    expect(screen.getByRole('button', { name: 'Edit OpenRouter' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Edit Acme' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Delete Acme' })).toBeDisabled();
    expect(screen.getByText('Remove linked model routes before deleting.')).toBeInTheDocument();
  });

  it('opens key management for the selected provider regardless of source', async () => {
    const onManageKeys = vi.fn();
    render(<ProviderOverviewTab onManageKeys={onManageKeys} />);

    for (const [name, provider] of [
      ['OpenRouter', 'openrouter'],
      ['Acme', 'acme'],
    ]) {
      const row = (await screen.findByText(name)).closest('tr')!;
      fireEvent.click(within(row).getByRole('button', { name: 'Manage keys' }));
      expect(onManageKeys).toHaveBeenLastCalledWith(provider);
    }
  });

  it('shows whether routing may use each provider, with its switch, in a Routing column', async () => {
    const onToggle = vi.fn();
    const routing: ProviderRouting = {
      providers: [
        {
          provider: 'openrouter',
          display_name: 'OpenRouter',
          model_count: 2,
          endpoint_count: 3,
          disabled: true,
        },
        // Known to routing, but not listed in the registry.
        {
          provider: 'legacy',
          display_name: 'Legacy',
          model_count: 0,
          endpoint_count: 0,
          disabled: true,
        },
      ],
      busy: false,
      onToggle,
      reload: vi.fn(),
    };
    render(<ProviderOverviewTab onManageKeys={vi.fn()} routing={routing} />);

    expect(await screen.findByRole('columnheader', { name: 'Routing' })).toBeInTheDocument();
    const openrouter = screen.getByText('OpenRouter').closest('tr')!;
    expect(within(openrouter).getByText('Disabled')).toBeInTheDocument();
    expect(within(openrouter).getByText('3 endpoints')).toBeInTheDocument();
    fireEvent.click(within(openrouter).getByRole('switch', { name: 'Enable openrouter' }));
    expect(onToggle).toHaveBeenCalledWith(routing.providers![0]);

    // No model routes through Acme: nothing to switch.
    const acme = screen.getByText('Acme').closest('tr')!;
    expect(within(acme).getByText('No routes')).toBeInTheDocument();
    expect(within(acme).queryByRole('switch')).toBeNull();

    // One the registry does not list can still be switched back on.
    expect(
      screen.getByRole('heading', { name: 'In routing, not in the registry' }),
    ).toBeInTheDocument();
    expect(screen.getByText('Legacy').closest('tr')).toBeNull();
    fireEvent.click(screen.getByRole('switch', { name: 'Enable legacy' }));
    expect(onToggle).toHaveBeenLastCalledWith(routing.providers![1]);
  });

  it('holds every routing switch while one is in flight, and refreshes routing with the registry', async () => {
    const reload = vi.fn();
    render(
      <ProviderOverviewTab
        onManageKeys={vi.fn()}
        routing={{
          providers: [
            {
              provider: 'acme',
              display_name: 'Acme',
              model_count: 3,
              endpoint_count: 1,
              disabled: false,
            },
          ],
          busy: true,
          onToggle: vi.fn(),
          reload,
        }}
      />,
    );

    expect(await screen.findByRole('switch', { name: 'Disable acme' })).toBeDisabled();
    expect(screen.getByText('1 endpoint')).toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: 'In routing, not in the registry' })).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    expect(reload).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(listProviderDefinitions).toHaveBeenCalledTimes(2));
  });

  it('shows no Routing column without the routing table', async () => {
    render(<ProviderOverviewTab onManageKeys={vi.fn()} />);

    await screen.findByText('OpenRouter');
    expect(screen.queryByRole('columnheader', { name: 'Routing' })).toBeNull();
    expect(screen.queryByRole('switch')).toBeNull();
  });

  it('says No key for a provider connected without one, not that it has none', async () => {
    vi.mocked(listProviderDefinitions).mockResolvedValue({
      adapter_kinds: ['openai_compat'],
      providers: [LAB_GPU, { ...ACME, keys_count: 0 }],
    });
    render(<ProviderOverviewTab onManageKeys={vi.fn()} />);

    const lab = (await screen.findByText('Lab GPU')).closest('tr')!;
    expect(within(lab).getByText('No key').parentElement).toHaveAttribute('title', KEYLESS_TITLE);
    expect(within(lab).queryByText('0')).toBeNull();
    // One that needs a key still counts the keys it lacks.
    const acme = screen.getByText('Acme').closest('tr')!;
    expect(within(acme).queryByText('No key')).toBeNull();
    expect(within(acme).getByText('0')).toBeInTheDocument();
  });

  it('says No key on the cards of a narrow window too', async () => {
    vi.stubGlobal('matchMedia', (query: string) => ({
      matches: true,
      media: query,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    }));
    vi.mocked(listProviderDefinitions).mockResolvedValue({
      adapter_kinds: ['openai_compat'],
      providers: [LAB_GPU],
    });
    render(<ProviderOverviewTab onManageKeys={vi.fn()} />);

    const card = (await screen.findByText('Lab GPU')).closest('li')!;
    expect(within(card).getByText('No key').parentElement).toHaveAttribute('title', KEYLESS_TITLE);
  });

  it('does not open deletion confirmation for a provider with linked models', async () => {
    render(<ProviderOverviewTab onManageKeys={vi.fn()} />);

    fireEvent.click(await screen.findByRole('button', { name: 'Delete Acme' }));

    expect(screen.queryByLabelText('Type acme to confirm')).not.toBeInTheDocument();
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('opens deletion confirmation for an unused custom provider', async () => {
    const response = await vi.mocked(listProviderDefinitions)();
    vi.mocked(listProviderDefinitions).mockResolvedValue({
      ...response,
      providers: response.providers.map((provider) => ({ ...provider, models_count: 0 })),
    });
    render(<ProviderOverviewTab onManageKeys={vi.fn()} />);

    fireEvent.click(await screen.findByRole('button', { name: 'Delete Acme' }));

    expect(screen.getByRole('dialog', { name: 'Delete provider “Acme”?' })).toHaveTextContent(
      'This cannot be undone.',
    );
    expect(screen.getByLabelText('Type acme to confirm')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Delete provider' })).toBeDisabled();
  });

  it('opens deletion confirmation for a built-in provider with linked models', async () => {
    const response = await vi.mocked(listProviderDefinitions)();
    vi.mocked(listProviderDefinitions).mockResolvedValue({
      ...response,
      providers: [
        {
          ...ACME,
          provider: 'kimi',
          display_name: 'Kimi',
          source: 'built_in',
          models_count: 3,
        },
      ],
    });
    vi.mocked(deleteProviderDefinition).mockResolvedValue({
      provider: 'kimi',
      deleted_keys: 2,
      removed_routes: 4,
      removed_models: 1,
    });
    const onRegistryChange = vi.fn();
    render(<ProviderOverviewTab onManageKeys={vi.fn()} onRegistryChange={onRegistryChange} />);

    const deleteButton = await screen.findByRole('button', { name: 'Delete Kimi' });
    expect(deleteButton).toBeEnabled();
    fireEvent.click(deleteButton);

    expect(screen.getByRole('dialog', { name: 'Delete provider “Kimi”?' })).toHaveTextContent(
      'from the model catalog',
    );
    fireEvent.change(screen.getByLabelText('Type kimi to confirm'), {
      target: { value: 'kimi' },
    });
    // Its routes leave the model catalog: the administrator's password confirms it.
    clickInDialog('Delete provider');
    expect(await within(confirmDialog()).findByRole('alert')).toHaveTextContent(
      'Enter your password to delete this provider.',
    );
    expect(deleteProviderDefinition).not.toHaveBeenCalled();

    fireEvent.change(screen.getByLabelText('Your password'), {
      target: { value: 'admin-password' },
    });
    clickInDialog('Delete provider');
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(vi.mocked(deleteProviderDefinition).mock.calls).toEqual([['kimi', 'admin-password']]);
    // The keys below list the registry's providers: they read it again.
    await waitFor(() => expect(onRegistryChange).toHaveBeenCalledTimes(1));
  });

  it('reads the registry again when the keys below it change', async () => {
    const { rerender } = render(<ProviderOverviewTab onManageKeys={vi.fn()} refreshKey={0} />);
    await screen.findByText('OpenRouter');
    expect(listProviderDefinitions).toHaveBeenCalledTimes(1);

    rerender(<ProviderOverviewTab onManageKeys={vi.fn()} refreshKey={1} />);
    await waitFor(() => expect(listProviderDefinitions).toHaveBeenCalledTimes(2));
  });

  describe('deleting', () => {
    beforeEach(() => {
      vi.mocked(listProviderDefinitions).mockResolvedValue({
        adapter_kinds: ['openai_compat'],
        providers: [{ ...ACME, models_count: 0 }],
      });
    });

    it('writes nothing on Cancel and deletes once after the slug is typed', async () => {
      vi.mocked(deleteProviderDefinition).mockResolvedValue({ provider: 'acme', deleted_keys: 2 });
      render(<ProviderOverviewTab onManageKeys={vi.fn()} />);

      fireEvent.click(await screen.findByRole('button', { name: 'Delete Acme' }));
      expect(confirmDialog()).toHaveTextContent('2 keys');
      clickInDialog('Cancel');
      expect(screen.queryByRole('dialog')).toBeNull();
      expect(deleteProviderDefinition).not.toHaveBeenCalled();

      fireEvent.click(screen.getByRole('button', { name: 'Delete Acme' }));
      fireEvent.change(screen.getByLabelText('Type acme to confirm'), {
        target: { value: 'acm' },
      });
      expect(screen.getByRole('button', { name: 'Delete provider' })).toBeDisabled();
      clickInDialog('Delete provider');
      expect(deleteProviderDefinition).not.toHaveBeenCalled();

      fireEvent.change(screen.getByLabelText('Type acme to confirm'), {
        target: { value: 'acme' },
      });
      // A custom provider takes nothing from the model catalog: no password.
      expect(screen.queryByLabelText('Your password')).toBeNull();
      clickInDialog('Delete provider');
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
      expect(vi.mocked(deleteProviderDefinition).mock.calls).toEqual([['acme']]);
      expect(toast.success).toHaveBeenCalledWith('Provider deleted');
      expect(listProviderDefinitions).toHaveBeenCalledTimes(2);
    });

    it('keeps the delete confirmation open with the error when deleting fails', async () => {
      vi.mocked(deleteProviderDefinition).mockRejectedValueOnce(new Error('provider in use'));
      render(<ProviderOverviewTab onManageKeys={vi.fn()} />);

      fireEvent.click(await screen.findByRole('button', { name: 'Delete Acme' }));
      fireEvent.change(screen.getByLabelText('Type acme to confirm'), {
        target: { value: 'acme' },
      });
      clickInDialog('Delete provider');

      expect(await within(confirmDialog()).findByRole('alert')).toHaveTextContent(
        'provider in use',
      );
      expect(deleteProviderDefinition).toHaveBeenCalledTimes(1);
    });
  });

  describe('adding', () => {
    async function fillAddForm() {
      render(<ProviderOverviewTab onManageKeys={vi.fn()} />);
      await screen.findByText('Acme');
      fireEvent.click(screen.getByRole('button', { name: 'Add provider' }));
      fireEvent.change(screen.getByLabelText('Display name'), { target: { value: 'New Co' } });
      fireEvent.change(screen.getByLabelText('Probe model ID'), { target: { value: 'm-1' } });
      fireEvent.change(screen.getByLabelText('Base URL'), {
        target: { value: 'https://api.new.test/v1' },
      });
      fireEvent.change(screen.getByLabelText('API key'), { target: { value: SECRET } });
    }

    function confirmWithPassword() {
      fireEvent.change(screen.getByLabelText('Your password'), {
        target: { value: 'admin-password' },
      });
    }

    it('probes directly, then adds the provider on Add provider, confirmed with the password', async () => {
      vi.mocked(probeProviderDefinition).mockResolvedValue(PROBE_OK);
      vi.mocked(createProviderDefinition).mockResolvedValue({ ...ACME, provider: 'new_co' });
      await fillAddForm();
      // Nothing is added before the probe has checked the form.
      expect(screen.getByRole('button', { name: 'Add' })).toBeDisabled();
      // Every added provider is OpenAI-compatible: said once, not offered as a choice.
      expect(screen.queryByLabelText('Adapter')).toBeNull();
      expect(screen.getByLabelText('Base URL')).toHaveAccessibleDescription(
        "The provider's OpenAI-compatible API.",
      );

      fireEvent.click(screen.getByRole('button', { name: 'Probe' }));
      expect(await screen.findByText('Probe successful')).toBeInTheDocument();
      // The probe stores nothing, so it runs without a confirmation.
      expect(screen.queryByRole('dialog')).toBeNull();
      expect(probeProviderDefinition).toHaveBeenCalledWith({
        default_base_url: 'https://api.new.test/v1',
        api_key: SECRET,
        probe_model_id: 'm-1',
      });

      expect(createProviderDefinition).not.toHaveBeenCalled();

      // Its Base URL receives requests and the key: the administrator's password confirms it.
      fireEvent.click(screen.getByRole('button', { name: 'Add' }));
      expect(await screen.findByRole('alert')).toHaveTextContent(
        'Enter your password to add this provider.',
      );
      expect(createProviderDefinition).not.toHaveBeenCalled();

      confirmWithPassword();
      fireEvent.click(screen.getByRole('button', { name: 'Add' }));
      expect(screen.queryByRole('dialog')).toBeNull();
      await waitFor(() => expect(screen.queryByLabelText('Display name')).toBeNull());
      expect(vi.mocked(createProviderDefinition).mock.calls).toEqual([
        [
          {
            provider: 'new_co',
            display_name: 'New Co',
            adapter_kind: 'openai_compat',
            default_base_url: 'https://api.new.test/v1',
            api_key: SECRET,
            api_key_label: null,
            probe_model_id: 'm-1',
            password: 'admin-password',
          },
        ],
      ]);
      expect(toast.success).toHaveBeenCalledWith('Provider added');
    });

    it('adds a server that takes no key without one', async () => {
      vi.mocked(probeProviderDefinition).mockResolvedValue(PROBE_OK);
      vi.mocked(createProviderDefinition).mockResolvedValue({ ...ACME, provider: 'new_co' });
      await fillAddForm();
      fireEvent.change(screen.getByLabelText('API key'), { target: { value: '  ' } });
      fireEvent.change(screen.getByLabelText('Key label'), { target: { value: 'Unused' } });
      expect(screen.getByLabelText('API key')).toHaveAccessibleDescription(
        'Optional: leave it blank for a server that takes none. A key added later under ' +
          'Manage keys is used from then on.',
      );
      // A label names a key; without one there is nothing to name.
      expect(screen.getByLabelText('Key label')).toBeDisabled();

      fireEvent.click(screen.getByRole('button', { name: 'Probe' }));
      await screen.findByText('Probe successful');
      expect(probeProviderDefinition).toHaveBeenCalledWith({
        default_base_url: 'https://api.new.test/v1',
        api_key: null,
        probe_model_id: 'm-1',
      });
      confirmWithPassword();
      fireEvent.click(screen.getByRole('button', { name: 'Add' }));

      await waitFor(() => expect(screen.queryByLabelText('Display name')).toBeNull());
      expect(vi.mocked(createProviderDefinition).mock.calls[0][0]).toMatchObject({
        api_key: null,
        api_key_label: null,
      });
    });

    it('keeps a slug typed by hand as typed, so its underscores survive', async () => {
      vi.mocked(probeProviderDefinition).mockResolvedValue(PROBE_OK);
      vi.mocked(createProviderDefinition).mockResolvedValue({ ...ACME, provider: 'lab_gpu-2' });
      await fillAddForm();
      const slug = screen.getByLabelText('Slug');
      // Made from the name, a slug has no separator at either end.
      expect(slug).toHaveValue('new_co');

      // Typed, each keystroke keeps the separator the next one continues.
      fireEvent.change(slug, { target: { value: 'Lab_' } });
      expect(slug).toHaveValue('lab_');
      fireEvent.change(slug, { target: { value: 'lab_gpu-' } });
      expect(slug).toHaveValue('lab_gpu-');
      fireEvent.change(slug, { target: { value: 'lab_gpu-2' } });
      // The name no longer changes a slug typed by hand.
      fireEvent.change(screen.getByLabelText('Display name'), { target: { value: 'Lab GPU' } });
      expect(slug).toHaveValue('lab_gpu-2');

      fireEvent.click(screen.getByRole('button', { name: 'Probe' }));
      await screen.findByText('Probe successful');
      confirmWithPassword();
      fireEvent.click(screen.getByRole('button', { name: 'Add' }));
      await waitFor(() => expect(createProviderDefinition).toHaveBeenCalledTimes(1));
      expect(vi.mocked(createProviderDefinition).mock.calls[0][0]).toMatchObject({
        provider: 'lab_gpu-2',
        display_name: 'Lab GPU',
      });
    });

    it('holds the form while the provider is being added, and adds it once', async () => {
      let finish!: (value: ProviderDefinitionItem) => void;
      vi.mocked(probeProviderDefinition).mockResolvedValue(PROBE_OK);
      vi.mocked(createProviderDefinition).mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            finish = resolve;
          }),
      );
      await fillAddForm();
      fireEvent.click(screen.getByRole('button', { name: 'Probe' }));
      await screen.findByText('Probe successful');
      confirmWithPassword();
      fireEvent.click(screen.getByRole('button', { name: 'Add' }));

      const adding = screen.getByRole('button', { name: 'Adding…' });
      expect(adding).toBeDisabled();
      expect(screen.getByRole('button', { name: 'Cancel' })).toBeDisabled();
      expect(screen.getByLabelText('Display name')).toBeDisabled();
      expect(screen.getByLabelText('API key')).toBeDisabled();
      fireEvent.click(adding);
      expect(createProviderDefinition).toHaveBeenCalledTimes(1);

      finish({ ...ACME, provider: 'new_co' });
      await waitFor(() => expect(screen.queryByLabelText('Display name')).toBeNull());
      expect(createProviderDefinition).toHaveBeenCalledTimes(1);
    });

    it("says why a name was refused in the gateway's words, not as a sign-up conflict", async () => {
      const reason =
        "The name deepseek is reserved for the gateway's built-in providers: a built-in " +
        "adapter or the deployment's environment keys use it. Choose another name.";
      vi.mocked(probeProviderDefinition).mockResolvedValue(PROBE_OK);
      vi.mocked(createProviderDefinition).mockRejectedValueOnce(
        new APIError('USER_ALREADY_EXISTS', reason, 409),
      );
      await fillAddForm();
      fireEvent.click(screen.getByRole('button', { name: 'Probe' }));
      await screen.findByText('Probe successful');
      confirmWithPassword();
      fireEvent.click(screen.getByRole('button', { name: 'Add' }));

      const alert = await screen.findByRole('alert');
      expect(alert).toHaveTextContent(reason);
      expect(alert).not.toHaveTextContent('This email is already registered');
      expect(screen.getByLabelText('Display name')).toHaveValue('New Co');
    });

    it('keeps the form with a masked error when creating fails, and adds it on a retry', async () => {
      vi.mocked(probeProviderDefinition).mockResolvedValue(PROBE_OK);
      vi.mocked(createProviderDefinition)
        .mockRejectedValueOnce(new Error(`upstream refused ${SECRET}`))
        .mockResolvedValueOnce({ ...ACME, provider: 'new_co' });
      await fillAddForm();
      fireEvent.click(screen.getByRole('button', { name: 'Probe' }));
      await screen.findByText('Probe successful');
      confirmWithPassword();
      fireEvent.click(screen.getByRole('button', { name: 'Add' }));

      const alert = await screen.findByRole('alert');
      expect(alert).toHaveTextContent('upstream refused ••••');
      expect(alert).not.toHaveTextContent(SECRET);
      expect(screen.queryByRole('dialog')).toBeNull();
      expect(screen.getByLabelText('Display name')).toHaveValue('New Co');
      expect(createProviderDefinition).toHaveBeenCalledTimes(1);

      fireEvent.click(screen.getByRole('button', { name: 'Add' }));
      await waitFor(() => expect(screen.queryByLabelText('Display name')).toBeNull());
      expect(createProviderDefinition).toHaveBeenCalledTimes(2);
      expect(toast.success).toHaveBeenCalledWith('Provider added');
    });
  });

  describe('connecting a GPU server', () => {
    /** The providers the open dialog was given, to check a new one against. */
    function listedInDialog(): string[] {
      const dialog = screen.getByRole('dialog', { name: 'Connect GPU server' });
      return within(within(dialog).getByRole('list', { name: 'Listed providers' }))
        .getAllByRole('listitem')
        .map((item) => item.textContent ?? '');
    }

    it('gives the dialog the providers the registry lists', async () => {
      render(<ProviderOverviewTab onManageKeys={vi.fn()} />);
      await screen.findByText('Acme');

      fireEvent.click(screen.getByRole('button', { name: 'Connect GPU server' }));
      expect(listedInDialog()).toEqual(['openrouter', 'acme']);

      fireEvent.click(screen.getByRole('button', { name: 'Close' }));
      expect(screen.queryByRole('dialog')).toBeNull();
    });

    it('reads the registry again once a server is connected, and routing once, through the page', async () => {
      const registry = await vi.mocked(listProviderDefinitions)();
      const reload = vi.fn();
      // As on the Providers page, where a registry change reads routing again.
      const onRegistryChange = vi.fn(reload);
      render(
        <ProviderOverviewTab
          onManageKeys={vi.fn()}
          onRegistryChange={onRegistryChange}
          routing={{ providers: [], busy: false, onToggle: vi.fn(), reload }}
        />,
      );
      await screen.findByText('Acme');
      fireEvent.click(screen.getByRole('button', { name: 'Connect GPU server' }));

      vi.mocked(listProviderDefinitions).mockResolvedValue({
        ...registry,
        providers: [...registry.providers, LAB_GPU],
      });
      fireEvent.click(screen.getByRole('button', { name: 'Server connected' }));

      // The dialog, still open on its results, checks against the new one too.
      await waitFor(() => expect(listedInDialog()).toEqual(['openrouter', 'acme', 'lab_gpu']));
      expect(screen.getByText('Lab GPU')).toBeInTheDocument();
      expect(onRegistryChange).toHaveBeenCalledTimes(1);
      // Once, by the page: the registry does not read routing a second time itself.
      expect(reload).toHaveBeenCalledTimes(1);
    });
  });

  describe('editing', () => {
    beforeEach(() => {
      vi.mocked(listProviderDefinitions).mockResolvedValue({
        adapter_kinds: ['openai_compat'],
        providers: [{ ...ACME, models_count: 0 }],
      });
    });

    async function openEditor() {
      render(<ProviderOverviewTab onManageKeys={vi.fn()} />);
      fireEvent.click(await screen.findByRole('button', { name: 'Edit Acme' }));
    }

    function save() {
      fireEvent.click(screen.getByRole('button', { name: 'Save changes to Acme' }));
    }

    it('shows the saved values read-only until Edit opens the editor', async () => {
      render(<ProviderOverviewTab onManageKeys={vi.fn()} />);
      await screen.findByText('Acme');
      expect(screen.queryByRole('textbox')).toBeNull();

      fireEvent.click(screen.getByRole('button', { name: 'Edit Acme' }));
      expect(screen.getByLabelText('Display name')).toHaveValue('Acme');
      expect(screen.getByLabelText('Base URL')).toHaveValue('https://api.acme.test/v1');
      expect(screen.getByText('No changes yet')).toBeVisible();
      expect(screen.getByRole('button', { name: 'Save changes to Acme' })).toBeDisabled();
    });

    it('keeps edits as drafts: Cancel writes nothing, and a value typed back is no change', async () => {
      await openEditor();
      const name = screen.getByLabelText('Display name');
      fireEvent.change(name, { target: { value: 'Acme Corp' } });
      expect(screen.getByText('1 unsaved change')).toBeVisible();
      fireEvent.change(name, { target: { value: 'Acme' } });
      expect(screen.getByRole('button', { name: 'Save changes to Acme' })).toBeDisabled();

      fireEvent.change(name, { target: { value: 'Acme Corp' } });
      fireEvent.click(screen.getByRole('button', { name: 'Cancel editing Acme' }));
      expect(screen.queryByLabelText('Display name')).toBeNull();
      expect(updateProviderDefinition).not.toHaveBeenCalled();

      fireEvent.click(screen.getByRole('button', { name: 'Edit Acme' }));
      expect(screen.getByLabelText('Display name')).toHaveValue('Acme');
    });

    it('saves the changed fields once on Save, with no confirmation', async () => {
      vi.mocked(updateProviderDefinition).mockResolvedValue({ ...ACME, display_name: 'Acme Corp' });
      await openEditor();
      fireEvent.change(screen.getByLabelText('Display name'), { target: { value: 'Acme Corp' } });
      expect(updateProviderDefinition).not.toHaveBeenCalled();

      save();
      expect(screen.queryByRole('dialog')).toBeNull();
      await waitFor(() => expect(screen.queryByLabelText('Display name')).toBeNull());
      expect(vi.mocked(updateProviderDefinition).mock.calls).toEqual([
        ['acme', { display_name: 'Acme Corp' }],
      ]);
      expect(toast.success).toHaveBeenCalledWith('Provider updated');
    });

    it('holds a second Save, Cancel and the fields while the save is in flight', async () => {
      let finish!: (value: ProviderDefinitionItem) => void;
      vi.mocked(updateProviderDefinition).mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            finish = resolve;
          }),
      );
      await openEditor();
      fireEvent.change(screen.getByLabelText('Display name'), { target: { value: 'Acme Corp' } });
      save();

      const saving = screen.getByRole('button', { name: 'Save changes to Acme' });
      expect(saving).toHaveTextContent('Saving…');
      expect(saving).toBeDisabled();
      expect(screen.getByRole('button', { name: 'Cancel editing Acme' })).toBeDisabled();
      expect(screen.getByLabelText('Display name')).toBeDisabled();
      fireEvent.submit(screen.getByRole('form', { name: 'Edit provider Acme' }));
      expect(updateProviderDefinition).toHaveBeenCalledTimes(1);

      finish({ ...ACME, display_name: 'Acme Corp' });
      await waitFor(() => expect(screen.queryByLabelText('Display name')).toBeNull());
      expect(updateProviderDefinition).toHaveBeenCalledTimes(1);
    });

    it('keeps the editor and drafts after a failure, says why, and saves on a retry', async () => {
      vi.mocked(updateProviderDefinition)
        .mockRejectedValueOnce(new Error('write failed'))
        .mockResolvedValueOnce({ ...ACME, display_name: 'Acme Corp' });
      await openEditor();
      fireEvent.change(screen.getByLabelText('Display name'), { target: { value: 'Acme Corp' } });
      save();

      expect(await screen.findByRole('alert')).toHaveTextContent('write failed');
      expect(screen.queryByRole('dialog')).toBeNull();
      expect(screen.getByLabelText('Display name')).toHaveValue('Acme Corp');

      save();
      await waitFor(() => expect(screen.queryByLabelText('Display name')).toBeNull());
      expect(updateProviderDefinition).toHaveBeenCalledTimes(2);
    });

    it('masks the probe key in a failed save of a new Base URL', async () => {
      vi.mocked(probeProviderDefinition).mockResolvedValue(PROBE_OK);
      vi.mocked(updateProviderDefinition).mockRejectedValueOnce(
        new Error(`upstream refused ${SECRET}`),
      );
      await openEditor();
      fireEvent.change(screen.getByLabelText('Base URL'), {
        target: { value: 'https://api2.acme.test/v1' },
      });
      fireEvent.change(screen.getByLabelText('API key'), { target: { value: SECRET } });
      fireEvent.change(screen.getByLabelText('Probe model ID'), { target: { value: 'm-1' } });
      fireEvent.click(screen.getByRole('button', { name: 'Probe' }));
      await screen.findByText('Probe successful');
      fireEvent.change(screen.getByLabelText('Your password'), {
        target: { value: 'admin-password' },
      });
      save();

      const alert = await screen.findByRole('alert');
      expect(alert).toHaveTextContent('upstream refused ••••');
      expect(alert).not.toHaveTextContent(SECRET);
      expect(screen.getByLabelText('API key')).toHaveValue(SECRET);
    });

    it('requires a probe for a new Base URL, then saves it with the probe key and model', async () => {
      vi.mocked(probeProviderDefinition).mockResolvedValue(PROBE_OK);
      vi.mocked(updateProviderDefinition).mockResolvedValue({
        ...ACME,
        default_base_url: 'https://api2.acme.test/v1',
      });
      await openEditor();
      fireEvent.change(screen.getByLabelText('Base URL'), {
        target: { value: 'https://api2.acme.test/v1' },
      });
      fireEvent.change(screen.getByLabelText('API key'), { target: { value: SECRET } });
      fireEvent.change(screen.getByLabelText('Probe model ID'), { target: { value: 'm-1' } });

      // The key and model only check the new Base URL, and the editor says so.
      expect(
        screen.getByText(
          'The new Base URL is probed with this model, and with this key if the server takes one; neither is stored.',
        ),
      ).toBeInTheDocument();

      save();
      expect(screen.getByRole('alert')).toHaveTextContent('Probe the new Base URL');
      expect(updateProviderDefinition).not.toHaveBeenCalled();

      fireEvent.click(screen.getByRole('button', { name: 'Probe' }));
      expect(await screen.findByText('Probe successful')).toBeInTheDocument();
      expect(screen.queryByRole('dialog')).toBeNull();

      // The stored keys go to the new Base URL: the administrator's password confirms it.
      save();
      expect(screen.getByRole('alert')).toHaveTextContent(
        'Enter your password to change the Base URL.',
      );
      expect(updateProviderDefinition).not.toHaveBeenCalled();

      fireEvent.change(screen.getByLabelText('Your password'), {
        target: { value: 'admin-password' },
      });
      save();
      await waitFor(() => expect(screen.queryByLabelText('Base URL')).toBeNull());
      expect(screen.queryByRole('dialog')).toBeNull();
      expect(vi.mocked(updateProviderDefinition).mock.calls).toEqual([
        [
          'acme',
          {
            display_name: 'Acme',
            default_base_url: 'https://api2.acme.test/v1',
            api_key: SECRET,
            probe_model_id: 'm-1',
            password: 'admin-password',
          },
        ],
      ]);
    });

    it('moves a server that takes no key to a new Base URL without one', async () => {
      vi.mocked(probeProviderDefinition).mockResolvedValue(PROBE_OK);
      vi.mocked(updateProviderDefinition).mockResolvedValue({
        ...ACME,
        default_base_url: 'http://10.0.0.6:8000/v1',
      });
      await openEditor();
      fireEvent.change(screen.getByLabelText('Base URL'), {
        target: { value: 'http://10.0.0.6:8000/v1' },
      });
      fireEvent.change(screen.getByLabelText('Probe model ID'), { target: { value: 'm-1' } });

      fireEvent.click(screen.getByRole('button', { name: 'Probe' }));
      await screen.findByText('Probe successful');
      expect(probeProviderDefinition).toHaveBeenCalledWith({
        default_base_url: 'http://10.0.0.6:8000/v1',
        api_key: null,
        probe_model_id: 'm-1',
      });
      fireEvent.change(screen.getByLabelText('Your password'), {
        target: { value: 'admin-password' },
      });
      save();

      await waitFor(() => expect(updateProviderDefinition).toHaveBeenCalledTimes(1));
      expect(vi.mocked(updateProviderDefinition).mock.calls[0][1]).toMatchObject({
        default_base_url: 'http://10.0.0.6:8000/v1',
        api_key: null,
        probe_model_id: 'm-1',
      });
    });

    it('asks no password for a rename that keeps the Base URL', async () => {
      vi.mocked(updateProviderDefinition).mockResolvedValue({ ...ACME, display_name: 'Acme Corp' });
      await openEditor();

      expect(screen.queryByLabelText('Your password')).toBeNull();
      fireEvent.change(screen.getByLabelText('Display name'), { target: { value: 'Acme Corp' } });
      save();

      await waitFor(() => expect(updateProviderDefinition).toHaveBeenCalledTimes(1));
      expect(vi.mocked(updateProviderDefinition).mock.calls[0][1]).toEqual({
        display_name: 'Acme Corp',
      });
    });
  });

  describe('editing a built-in provider', () => {
    const ZAI: ProviderDefinitionItem = {
      provider: 'zai',
      display_name: 'ZAI',
      adapter_kind: 'zai',
      default_base_url: 'https://api.z.ai/api/paas/v4/',
      source: 'built_in',
      status: 'active',
      keys_count: 1,
      models_count: 4,
      created_at: null,
      updated_at: null,
    };

    function listing(provider: ProviderDefinitionItem) {
      vi.mocked(listProviderDefinitions).mockResolvedValue({
        adapter_kinds: ['openai_compat'],
        providers: [provider],
      });
    }

    it('renames it, leaving the Base URL to its routes', async () => {
      listing(ZAI);
      vi.mocked(updateProviderDefinition).mockResolvedValue({ ...ZAI, display_name: 'Z.ai' });
      render(<ProviderOverviewTab onManageKeys={vi.fn()} />);
      fireEvent.click(await screen.findByRole('button', { name: 'Edit ZAI' }));

      const baseUrl = screen.getByLabelText('Base URL');
      expect(baseUrl).toHaveValue('https://api.z.ai/api/paas/v4/');
      expect(baseUrl).toBeDisabled();
      expect(screen.getByRole('link', { name: 'Routing' })).toHaveAttribute(
        'href',
        '/dashboard/admin/routing',
      );
      expect(screen.queryByLabelText('API key')).toBeNull();
      expect(screen.queryByRole('button', { name: 'Probe' })).toBeNull();

      fireEvent.change(screen.getByLabelText('Display name'), { target: { value: ' Z.ai ' } });
      expect(screen.getByText('1 unsaved change')).toBeVisible();
      fireEvent.click(screen.getByRole('button', { name: 'Save changes to ZAI' }));

      await waitFor(() => expect(screen.queryByLabelText('Display name')).toBeNull());
      expect(vi.mocked(updateProviderDefinition).mock.calls).toEqual([
        ['zai', { display_name: 'Z.ai' }],
      ]);
      expect(toast.success).toHaveBeenCalledWith('Provider updated');
    });

    it('renames one whose routes name no Base URL the registry can show', async () => {
      listing({ ...ZAI, default_base_url: '' });
      vi.mocked(updateProviderDefinition).mockResolvedValue({ ...ZAI, display_name: 'Z.ai' });
      render(<ProviderOverviewTab onManageKeys={vi.fn()} />);
      fireEvent.click(await screen.findByRole('button', { name: 'Edit ZAI' }));

      expect(screen.getByLabelText('Base URL')).toHaveAttribute('placeholder', 'Set by each route');
      fireEvent.change(screen.getByLabelText('Display name'), { target: { value: 'Z.ai' } });
      fireEvent.click(screen.getByRole('button', { name: 'Save changes to ZAI' }));

      await waitFor(() => expect(screen.queryByLabelText('Display name')).toBeNull());
      expect(screen.queryByRole('alert')).toBeNull();
      expect(vi.mocked(updateProviderDefinition).mock.calls).toEqual([
        ['zai', { display_name: 'Z.ai' }],
      ]);
    });
  });
});
