// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { fetchWithAuth } from '@/lib/api/client';
import { type NimbusInstances, type NimbusInstance } from '@/lib/api/nimbus';
import { chooseValue } from '@/test-utils/select';
import { NimbusLocalEngines, useNimbusModel } from './NimbusLocalEngines';
import { useConfirmAction } from '@/components/features/admin/confirm/useConfirmAction';

vi.mock('@/lib/api/admin', () => ({
  listProviderKeys: vi.fn(async (provider: string) => ({
    provider,
    keys:
      provider === 'sglang' ? [{ id: 'stored-id', key_prefix: 'sk-abc', label: 'Inference' }] : [],
  })),
}));

vi.mock('@/lib/api/client', async (original) => ({
  ...(await original<typeof import('@/lib/api/client')>()),
  fetchWithAuth: vi.fn(),
}));

const profile = JSON.stringify({
  name: 'example/model',
  workload: 'chat',
  context_tokens: 8192,
  kv_capacity_tokens: 65536,
  step: {},
  provider: {},
  slo: { ttft_fixed_ms: 400, tpot_ms: 35 },
});
const instance: NimbusInstance = {
  instance_id: 'gpu-1',
  label: 'GPU One',
  enabled: true,
  policy: 'eager',
  engine_url: 'http://gpu-1:30000',
  kv_events_endpoint: null,
  base_profile_json: profile,
  slo_override: { ttft_fixed_ms: 800 },
  lease_socket: '/run/nimbus/gpu-1/lease.sock',
  state: 'running',
  pid: 152,
  uptime_sec: 120.2,
  restart_count: 1,
  draining_requests: 0,
  error_code: null,
  error_summary: null,
  router_state: {
    policy: 'lazy',
    leases: 2,
    residents: 3,
    waiting: 1,
    kv_capacity: 65536,
    kv_in_use: 420,
    cache_mirror: { kind: 'zmq', subscribed: true },
    engine_sync: { enabled: true, last_poll_ok: true },
  },
  models: ['example/model'],
};
const path = '/admin/nimbus/instances';
const request = vi.mocked(fetchWithAuth);
let snapshot: NimbusInstances;
let client: QueryClient;

const engine = {
  instance_id: instance.instance_id,
  route_id: 'nimbus-0123456789abcdef',
  base_url: 'http://gpu-1:30000/v1',
  provider_model_id: 'example/model',
  api_key_id: null,
  admission_lease_socket: instance.lease_socket,
  weight: 1,
  disabled: false,
};
const scopedPath = `${path}?model_id=example%2Fmodel`;
const savePath = '/admin/nimbus/model?model_id=example%2Fmodel';
function Harness() {
  const writes = useConfirmAction();
  const query = useNimbusModel('example/model');
  return (
    <>
      {writes.dialog}
      <NimbusLocalEngines
        query={query}
        writes={writes}
        modelId="example/model"
        strategy="fixed"
        staticCount={0}
        onRefresh={vi.fn()}
        onEditingChange={vi.fn()}
      />
    </>
  );
}

function show() {
  render(
    <QueryClientProvider client={client}>
      <Harness />
    </QueryClientProvider>,
  );
}
function change(label: string, value: string) {
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
}
const button = (name: string) => screen.getByRole('button', { name });
const writes = () => request.mock.calls.filter(([, , opts]) => opts?.method);
const body = () => JSON.parse(String(writes().at(-1)?.[2]?.body));

beforeEach(() => {
  client = new QueryClient();
  snapshot = {
    epoch: '10',
    revision: 3,
    model: {
      active: false,
      remote_strategy: 'fixed',
      cloud_ttft: null,
      cloud_max_input_tokens: null,
      engines: [engine],
    },
    manager_reachable: true,
    manager_applied: true,
    runtime_dir: '/run/nimbus',
    kv_endpoint_required: false,
    instances: [instance],
    external_sockets: [{ path: '/external.sock', models: ['remote'] }],
  };
  request.mockReset().mockImplementation(async () => Response.json(snapshot));
});
afterEach(() => {
  cleanup();
  client.clear();
});

describe('Nimbus management', () => {
  it('rejects the unscoped response from an older worker without showing other models', async () => {
    request.mockResolvedValueOnce(Response.json({ ...snapshot, model: undefined }));
    show();
    expect(await screen.findByRole('alert')).toHaveTextContent(/Retry after the upgrade/);
    expect(screen.queryByText(instance.label)).not.toBeInTheDocument();
    expect(button('Add local engine')).toBeDisabled();
    fireEvent.click(button('Retry'));
    await screen.findByText('Running');
  });

  it.each([true, false])(
    'polls at five seconds only with managed processes (managed=%s)',
    async (managed) => {
      if (!managed) {
        snapshot.instances = [];
        snapshot.model.engines = [];
      }
      vi.useFakeTimers();
      try {
        show();
        await act(async () => {
          await vi.advanceTimersByTimeAsync(10);
        });
        expect(request).toHaveBeenCalledTimes(1);
        expect(request.mock.calls[0][1]).toBe(scopedPath);
        await act(async () => {
          await vi.advanceTimersByTimeAsync(4800);
        });
        expect(request).toHaveBeenCalledTimes(1);
        await act(async () => {
          await vi.advanceTimersByTimeAsync(300);
        });
        expect(request).toHaveBeenCalledTimes(managed ? 2 : 1);
      } finally {
        vi.useRealTimers();
      }
    },
  );

  it('edits the process of a static route without replacing the model binding', async () => {
    snapshot.model.engines = [];
    show();
    fireEvent.click(await screen.findByRole('button', { name: 'Edit' }));
    expect(screen.queryByLabelText('Provider model ID')).not.toBeInTheDocument();
    change('Engine name', 'New name');
    fireEvent.click(button('Save changes'));
    await waitFor(() => expect(writes()).toHaveLength(1));
    expect(writes()[0][1]).toBe(`${path}/gpu-1`);
    expect(body()).toMatchObject({
      label: 'New name',
      engine_url: instance.engine_url,
      expected_revision: 3,
      expected_epoch: '10',
    });
    expect(body()).not.toHaveProperty('engines');
  });

  it('shows a single-row summary with active policy and surfaces errors without peacetime clutter', async () => {
    snapshot.instances = [
      { ...instance, error_code: 'engine_unreachable', error_summary: 'Connection failed' },
    ];
    show();
    expect(await screen.findByText('Running')).toBeInTheDocument();
    expect(screen.getByText('http://gpu-1:30000 · example/model · lazy')).toBeVisible();
    expect(screen.getByText('engine_unreachable')).toBeInTheDocument();
    expect(screen.getByText(/Connection failed/)).toBeInTheDocument();
    expect(screen.queryAllByRole('term')).toEqual([]);
    expect(screen.queryByText(/PID /)).not.toBeInTheDocument();
    expect(screen.queryByText(/420 \/ 65536/)).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Add local engine' })).not.toBeInTheDocument();
    expect(screen.getByText(/Inactive while policy is Fixed/)).toBeVisible();
    expect(screen.queryByText(instance.lease_socket)).not.toBeInTheDocument();
    expect(screen.queryByText(instance.instance_id)).not.toBeInTheDocument();
    expect(button('Remove')).toBeDisabled();
  });

  it.each([
    [
      'silent when ZMQ is subscribed and load_apart is below threshold',
      {
        cache_mirror: { kind: 'zmq', subscribed: true },
        engine_sync: { enabled: true, last_poll_ok: true, load_apart: 39 },
      },
      null,
    ],
    [
      'warns when ZMQ cache mirror disconnects',
      {
        cache_mirror: { kind: 'zmq', subscribed: false },
        engine_sync: { enabled: true, last_poll_ok: true },
      },
      /ZMQ KV cache mirror is disconnected/,
    ],
    [
      'warns when SGLang load polling fails',
      {
        cache_mirror: { kind: 'zmq', subscribed: true },
        engine_sync: { enabled: true, last_poll_ok: false },
      },
      /SGLang load polling \(\/v1\/loads\) failed/,
    ],
    [
      'warns when SGLang load diverges across 40 consecutive polls',
      {
        cache_mirror: { kind: 'zmq', subscribed: true },
        engine_sync: { enabled: true, last_poll_ok: true, load_apart: 40 },
      },
      /SGLang engine load disagrees/,
    ],
  ] as const)('renders exception-only health notices (%s)', async (_, router_state, expected) => {
    snapshot.instances = [{ ...instance, router_state }];
    show();
    await screen.findByText('Running');
    if (expected === null) {
      expect(screen.queryByText(/ZMQ KV cache mirror/)).not.toBeInTheDocument();
      expect(screen.queryByText(/SGLang/)).not.toBeInTheDocument();
    } else {
      expect(screen.getByText(expected)).toBeVisible();
    }
  });

  it('disables the managed engine switch when its process status is unavailable', async () => {
    snapshot.instances = [];
    show();
    await screen.findByText('Process status unavailable');
    expect(screen.getByRole('switch', { name: 'Enabled' })).toBeDisabled();
  });

  it('keeps external sockets available if the manager is offline', async () => {
    snapshot.manager_reachable = false;
    snapshot.instances = [];
    snapshot.model.engines = [
      { ...engine, instance_id: null, admission_lease_socket: '/external.sock' },
    ];
    show();
    expect(await screen.findByText(/nimbus-manager is unreachable/)).toBeInTheDocument();
    expect(screen.getByText(/external.sock/)).toBeVisible();
    expect(screen.queryByRole('button', { name: 'Add local engine' })).not.toBeInTheDocument();
    fireEvent.click(button('Edit'));
    expect(screen.getByLabelText('Lease socket')).toHaveAttribute('readonly');
    expect(screen.getByLabelText('SGLang Engine URL')).toHaveAttribute('readonly');
  });

  it('toggles route state on external engines and shows a single Enabled switch on managed engines', async () => {
    const ext = { ...engine, instance_id: null, admission_lease_socket: '/external.sock' };
    snapshot.instances = [];
    snapshot.model.engines = [ext];
    show();
    const switches = await screen.findAllByRole('switch', { name: 'Enabled' });
    expect(switches).toHaveLength(1);
    fireEvent.click(switches[0]);
    await waitFor(() => expect(writes()).toHaveLength(1));
    expect(writes()[0][1]).toBe(savePath);
    expect(body()).toMatchObject({ strategy: 'fixed', engines: [{ ...ext, disabled: true }] });
  });

  it('explains loopback addresses without rewriting the engine URL', async () => {
    snapshot.instances = [];
    snapshot.model.engines = [];
    show();
    await screen.findByText('No local routes configured.');
    fireEvent.click(button('Add local engine'));
    for (const host of ['localhost', '127.0.0.1', '[::1]']) {
      const url = `http://${host}:30000`;
      change('SGLang Engine URL', url);
      expect(screen.getByLabelText('SGLang Engine URL')).toHaveValue(url);
      expect(screen.getByText(/host\.docker\.internal/)).toBeVisible();
    }
    change('SGLang Engine URL', 'http://localhost.example.org:30000');
    expect(screen.queryByText(/host\.docker\.internal/)).toBeNull();
    expect(writes()).toHaveLength(0);
  });

  it('adds an external engine without creating a managed process or changing policy', async () => {
    snapshot.instances = [];
    snapshot.model.engines = [];
    snapshot.strategy = 'fixed';
    show();
    await screen.findByText('No local routes configured.');
    fireEvent.click(button('Add local engine'));
    fireEvent.click(screen.getByLabelText('External socket'));
    expect(screen.queryByLabelText('Calibrated Profile JSON')).not.toBeInTheDocument();
    expect(screen.queryByLabelText('Local weight')).not.toBeInTheDocument();
    change('SGLang Engine URL', 'http://gpu-2:30000/v1/');
    change('Provider model ID', 'model-b');
    change('Lease socket', '/run/nimbus/alias/lease.sock');
    fireEvent.click(button('Add engine'));
    expect(screen.getByRole('alert')).toHaveTextContent('outside the managed runtime directory');
    expect(writes()).toHaveLength(0);
    change('Lease socket', '/external.sock');
    fireEvent.click(button('Add engine'));
    await waitFor(() => expect(writes()).toHaveLength(1));
    expect(body()).toMatchObject({ strategy: 'fixed', cloud_ttft: null });
    expect(body().engines).toEqual([
      {
        base_url: 'http://gpu-2:30000/v1',
        provider_model_id: 'model-b',
        weight: 1,
        disabled: false,
        admission_lease_socket: '/external.sock',
        api_key_id: null,
      },
    ]);
  });

  it.each(['restart', 'stop', 'start'])(
    'sends a versioned %s without force and refreshes',
    async (action) => {
      if (action === 'start')
        snapshot.instances = [{ ...instance, enabled: false, state: 'stopped' }];
      show();
      await screen.findByRole('article');
      fireEvent.click(
        action === 'restart' ? button('Restart') : screen.getByRole('switch', { name: 'Enabled' }),
      );
      await waitFor(() => expect(request).toHaveBeenCalledTimes(3));
      expect(writes()[0][1]).toBe(`${path}/gpu-1/${action}?expected_epoch=10&expected_revision=3`);
      expect(writes()[0][2]?.method).toBe('POST');
      expect(request.mock.calls.at(-1)?.[1]).toBe(scopedPath);
    },
  );

  it.each(['stop', 'restart'])(
    'confirms and fences force %s to the draining PID',
    async (action) => {
      snapshot.instances = [{ ...instance, state: 'draining', draining_requests: 4 }];
      show();
      await screen.findByText('Draining (4 in flight)');
      const name = action === 'restart' ? 'Force Restart' : 'Force Stop';
      fireEvent.click(button(name));
      const dialog = within(screen.getByRole('dialog'));
      expect(
        dialog.getByText(/interrupt 4 remaining local streaming requests on PID 152/),
      ).toBeInTheDocument();
      expect(writes()).toEqual([]);
      fireEvent.click(dialog.getByRole('button', { name }));
      await waitFor(() => expect(writes()).toHaveLength(1));
      expect(writes()[0][1]).toBe(
        `${path}/gpu-1/${action}?expected_epoch=10&expected_revision=3&force=true&force_pid=152`,
      );
    },
  );

  it('does not force a replacement process after confirmation', async () => {
    snapshot.instances = [{ ...instance, state: 'draining' }];
    show();
    fireEvent.click(await screen.findByRole('button', { name: 'Force Stop' }));
    snapshot.instances = [{ ...instance, state: 'draining', pid: 200 }];
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Force Stop' }));
    expect(await screen.findByText(/same process is still draining/)).toBeInTheDocument();
    expect(writes()).toEqual([]);
  });

  const stopped: NimbusInstance = {
    ...instance,
    state: 'stopped',
    enabled: false,
    pid: null,
    models: [],
  };

  it.each([
    ['running', { ...instance, models: [] }],
    ['still enabled', { ...stopped, enabled: true }],
    ['draining', { ...stopped, state: 'draining' }],
  ] as const)('blocks deletion of an instance that is %s', async (_, item) => {
    snapshot.instances = [{ ...item, models: [...item.models] }];
    show();
    expect(await screen.findByRole('button', { name: 'Remove' })).toBeDisabled();
  });

  it.each(['manager_reachable', 'manager_applied'] as const)(
    'requires current manager confirmation before deletion when %s is false',
    async (key) => {
      snapshot[key] = false;
      snapshot.instances = [stopped];
      show();
      expect(await screen.findByRole('button', { name: 'Remove' })).toBeDisabled();
    },
  );

  it('removes a stopped engine and its binding together', async () => {
    snapshot.instances = [stopped];
    show();
    fireEvent.click(await screen.findByRole('button', { name: 'Remove' }));
    fireEvent.click(
      within(screen.getByRole('dialog')).getByRole('button', { name: 'Remove engine' }),
    );
    await waitFor(() => expect(writes()).toHaveLength(1));
    expect(writes()[0][1]).toBe(savePath);
    expect(writes()[0][2]?.method).toBe('PUT');
    expect(body()).toMatchObject({ engines: [], expected_epoch: '10', expected_revision: 3 });
  });

  it('validates the profile, previews a file and sends only explicit SLO overrides after reauthentication', async () => {
    snapshot.instances = [];
    snapshot.model.engines = [];
    snapshot.strategy = 'fixed';
    show();
    await screen.findByText('No local routes configured.');
    fireEvent.click(button('Add local engine'));
    expect(screen.queryByLabelText('Instance ID')).not.toBeInTheDocument();
    expect(screen.queryByLabelText('Local weight')).not.toBeInTheDocument();
    change('SGLang Engine URL', 'http://gpu-2:30000');
    change('ZMQ KV Events Endpoint', 'tcp://gpu-2:5557');
    change('Calibrated Profile JSON', '{}');
    expect(screen.getByRole('alert')).toHaveTextContent('valid Nimbus profile');
    expect(button('Add engine')).toBeDisabled();
    const file = new File([profile], 'profile.json');
    fireEvent.change(screen.getByLabelText('Upload calibrated profile'), {
      target: { files: [file] },
    });
    await screen.findByText(/example\/model · Context 8192 tokens · KV capacity 65536 tokens/);
    expect(screen.getByLabelText('TTFT fixed (ms)')).toHaveAttribute('placeholder', '400');
    expect(screen.getByLabelText('Provider model ID')).toHaveValue('example/model');
    change('Provider model ID', 'model-custom');
    await waitFor(() => expect(screen.getByLabelText('API key')).toBeEnabled());
    chooseValue(screen.getByLabelText('API key'), 'stored-id');
    change('TTFT per token (ms)', '0');
    change('TPOT (ms)', '25.5');
    request.mockResolvedValueOnce(
      Response.json(
        { detail: 'Confirm', error_code: 'ADMIN_CONFIRMATION_REQUIRED' },
        { status: 403 },
      ),
    );
    fireEvent.click(button('Add engine'));
    await screen.findByRole('dialog');
    expect(body()).not.toHaveProperty('password');
    change('Your password', 'test-only');
    fireEvent.click(button('Save engine'));
    await waitFor(() => expect(writes()).toHaveLength(2));
    expect(writes()[1][1]).toBe(savePath);
    expect(writes()[1][2]?.method).toBe('PUT');
    expect(body()).toEqual({
      strategy: 'fixed',
      remote_strategy: 'fixed',
      cloud_ttft: null,
      cloud_max_input_tokens: null,
      engines: [
        {
          base_url: 'http://gpu-2:30000/v1',
          provider_model_id: 'model-custom',
          api_key_id: 'stored-id',
          admission_lease_socket: null,
          weight: 1,
          disabled: false,
          spec: {
            engine_url: 'http://gpu-2:30000',
            kv_events_endpoint: 'tcp://gpu-2:5557',
            label: '',
            enabled: false,
            policy: 'certified_commit',
            base_profile_json: profile,
            slo_override: { ttft_per_token_ms: 0, tpot_ms: 25.5 },
          },
        },
      ],
      expected_epoch: '10',
      expected_revision: 3,
      expected_strategy: 'fixed',
      password: 'test-only',
    });
  });

  it('locks engine removal and external disable while Nimbus is active, but keeps managed stop enabled', async () => {
    snapshot.strategy = 'nimbus';
    snapshot.model.active = true;
    snapshot.instances = [stopped];
    show();
    const removeBtn = await screen.findByRole('button', { name: 'Remove' });
    expect(removeBtn).toBeDisabled();
    expect(removeBtn).toHaveAttribute(
      'title',
      expect.stringContaining('Switch Routing policy to Fixed or RouteWise before removing'),
    );

    cleanup();
    client.clear();
    snapshot.instances = [instance];
    show();
    expect(await screen.findByRole('switch', { name: 'Enabled' })).toBeEnabled();

    cleanup();
    client.clear();
    snapshot.instances = [];
    snapshot.model.engines = [
      { ...engine, instance_id: null, admission_lease_socket: '/external.sock' },
    ];
    show();
    const extSwitch = await screen.findByRole('switch', { name: 'Enabled' });
    expect(extSwitch).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Remove' })).toBeDisabled();
  });

  it('keeps engine URLs immutable and requires an explicit TCP endpoint in strict mode', async () => {
    snapshot.kv_endpoint_required = true;
    snapshot.instances = [stopped];
    show();
    fireEvent.click(await screen.findByRole('button', { name: 'Edit' }));
    expect(screen.getByLabelText('SGLang Engine URL')).toHaveAttribute('readonly');
    const kv = screen.getByLabelText('ZMQ KV Events Endpoint');
    expect(kv).toBeRequired();
    fireEvent.click(button('Save changes'));
    expect(writes()).toHaveLength(0);
    change('ZMQ KV Events Endpoint', 'http://example.org:5557');
    expect(kv).toBeInvalid();
    change('ZMQ KV Events Endpoint', 'tcp://example.org:5557');
    fireEvent.click(button('Save changes'));
    await waitFor(() => expect(writes()).toHaveLength(1));
    expect(body().engines[0].spec).toMatchObject({
      engine_url: instance.engine_url,
      kv_events_endpoint: 'tcp://example.org:5557',
    });
  });

  it('keeps the original edit version across polling and preserves the draft on conflict', async () => {
    show();
    fireEvent.click(await screen.findByRole('button', { name: 'Edit' }));
    expect(screen.queryByLabelText('Instance ID')).not.toBeInTheDocument();
    expect(screen.getByLabelText('SGLang Engine URL')).toHaveAttribute('readonly');
    expect(screen.getByText(/To switch hosts/)).toBeVisible();
    expect(screen.getByLabelText('ZMQ KV Events Endpoint')).not.toBeRequired();
    chooseValue(screen.getByLabelText('Policy'), 'certified_commit');
    change('TTFT fixed (ms)', '');
    snapshot = {
      ...snapshot,
      epoch: '12',
      revision: 1,
      instances: [{ ...instance, label: 'Newer' }],
    };
    await client.invalidateQueries({ queryKey: ['admin', 'nimbus', 'instances', 'example/model'] });
    await screen.findByRole('heading', { name: 'Newer' });
    snapshot = { ...snapshot, revision: 2, instances: [{ ...instance, label: 'Latest' }] };
    request.mockResolvedValueOnce(
      Response.json({ detail: 'Nimbus settings changed.' }, { status: 409 }),
    );
    fireEvent.click(button('Save changes'));
    expect(await screen.findByRole('alert')).toHaveTextContent('Nimbus settings changed.');
    expect(await screen.findByRole('heading', { name: 'Latest' })).toBeVisible();
    expect(screen.getByLabelText('Engine name')).toHaveValue('GPU One');
    expect(writes()[0][1]).toBe(savePath);
    expect(writes()[0][2]?.method).toBe('PUT');
    expect(body()).toMatchObject({ expected_epoch: '10', expected_revision: 3 });
    expect(body().engines[0]).toEqual({
      ...engine,
      admission_lease_socket: null,
      spec: {
        engine_url: instance.engine_url,
        kv_events_endpoint: null,
        label: instance.label,
        enabled: true,
        policy: 'certified_commit',
        base_profile_json: profile,
        slo_override: null,
      },
    });
  });
});
