// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { fetchWithAuth } from '@/lib/api/client';
import { nimbusInstancesQuery, type NimbusInstances, type NimbusInstance } from '@/lib/api/nimbus';
import { chooseValue } from '@/test-utils/select';
import { NimbusManagementTab } from './NimbusManagementTab';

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

function show() {
  render(
    <QueryClientProvider client={client}>
      <NimbusManagementTab />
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
  it('shows active policy, cache, sync, bindings and failures without raw process logs', async () => {
    snapshot.instances = [
      { ...instance, error_code: 'engine_unreachable', error_summary: 'Connection failed' },
    ];
    show();
    expect(await screen.findByText('Running')).toBeInTheDocument();
    expect(screen.getAllByRole('term').map((term) => term.textContent)).toEqual([
      'Policy',
      'Active requests',
      'KV cache (tokens)',
      'ZMQ cache mirror',
      'Engine sync',
    ]);
    for (const text of [
      'lazy',
      '420 / 65536',
      'Subscribed',
      'In sync',
      'engine_unreachable',
      '/external.sock',
    ]) {
      expect(screen.getByText(text)).toBeInTheDocument();
    }
    expect(screen.getByRole('link', { name: 'example/model' })).toHaveAttribute(
      'href',
      '/dashboard/admin/routing?model=example%2Fmodel',
    );
    expect(button('Delete')).toBeDisabled();
  });

  it.each([
    [{ leases: 2, in_flight: 1, residents: 3, waiting: 1 }, '5'],
    [{ leases: 7, in_flight: 1, residents: 3, waiting: 1 }, '7'],
    [{ in_flight: 2, waiting: null }, '2'],
    [{ leases: 0 }, '0'],
    [{ policy: 'lazy' }, '—'],
    [{ leases: null }, '—'],
    [null, '—'],
  ] as const)('shows active requests for router state %j', async (router_state, expected) => {
    snapshot.instances = [{ ...instance, router_state }];
    show();
    const label = await screen.findByText('Active requests');
    expect(label.nextElementSibling?.textContent).toBe(expected);
  });

  it('keeps external sockets available if the manager is offline', async () => {
    snapshot.manager_reachable = false;
    snapshot.instances = [];
    show();
    expect(await screen.findByText(/nimbus-manager is unreachable/)).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'remote' })).toHaveAttribute(
      'href',
      '/dashboard/admin/routing?model=remote',
    );
    expect(button('New instance')).toBeEnabled();
  });

  it.each(['restart', 'stop', 'start'])(
    'sends a versioned %s without force and refreshes',
    async (action) => {
      if (action === 'start')
        snapshot.instances = [{ ...instance, enabled: false, state: 'stopped' }];
      show();
      await screen.findByRole('article');
      fireEvent.click(action === 'restart' ? button('Restart') : screen.getByRole('switch'));
      await waitFor(() => expect(request).toHaveBeenCalledTimes(3));
      expect(writes()[0][1]).toBe(`${path}/gpu-1/${action}?expected_epoch=10&expected_revision=3`);
      expect(writes()[0][2]?.method).toBe('POST');
      expect(request.mock.calls.at(-1)?.[1]).toBe(path);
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
    ['linked', { ...stopped, models: ['example/model'] }],
    ['running', { ...instance, models: [] }],
    ['still enabled', { ...stopped, enabled: true }],
    ['draining', { ...stopped, state: 'draining' }],
  ] as const)('blocks deletion of an instance that is %s', async (_, item) => {
    snapshot.instances = [{ ...item, models: [...item.models] }];
    show();
    expect(await screen.findByRole('button', { name: 'Delete' })).toBeDisabled();
  });

  it.each(['manager_reachable', 'manager_applied'] as const)(
    'requires current manager confirmation before deletion when %s is false',
    async (key) => {
      snapshot[key] = false;
      snapshot.instances = [stopped];
      show();
      expect(await screen.findByRole('button', { name: 'Delete' })).toBeDisabled();
    },
  );

  it('confirms removal of an unbound stopped instance', async () => {
    snapshot.instances = [stopped];
    show();
    fireEvent.click(await screen.findByRole('button', { name: 'Delete' }));
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Delete' }));
    await waitFor(() => expect(writes()).toHaveLength(1));
    expect(writes()[0].slice(1)).toEqual([
      `${path}/gpu-1?expected_epoch=10&expected_revision=3`,
      { method: 'DELETE' },
    ]);
  });

  it('validates the profile, previews a file and sends only explicit SLO overrides after reauthentication', async () => {
    show();
    fireEvent.click(await screen.findByRole('button', { name: 'New instance' }));
    change('Instance ID', 'gpu-2');
    change('SGLang Engine URL', 'http://gpu-2:30000');
    change('ZMQ KV Events Endpoint', 'tcp://gpu-2:5557');
    change('Calibrated Profile JSON', '{}');
    expect(screen.getByRole('alert')).toHaveTextContent('valid Nimbus profile');
    expect(button('Create instance')).toBeDisabled();
    const file = new File([profile], 'profile.json');
    fireEvent.change(screen.getByLabelText('Upload calibrated profile'), {
      target: { files: [file] },
    });
    await screen.findByText(/example\/model · Context 8192 tokens · KV capacity 65536 tokens/);
    expect(screen.getByLabelText('TTFT fixed (ms)')).toHaveAttribute('placeholder', '400');
    change('TTFT per token (ms)', '0');
    change('TPOT (ms)', '25.5');
    request.mockResolvedValueOnce(
      Response.json(
        { detail: 'Confirm', error_code: 'ADMIN_CONFIRMATION_REQUIRED' },
        { status: 403 },
      ),
    );
    fireEvent.click(button('Create instance'));
    await screen.findByRole('dialog');
    expect(body()).not.toHaveProperty('password');
    change('Your password', 'test-only');
    fireEvent.click(button('Save instance'));
    await waitFor(() => expect(writes()).toHaveLength(2));
    expect(writes()[1][1]).toBe(path);
    expect(writes()[1][2]?.method).toBe('POST');
    expect(body()).toEqual({
      instance_id: 'gpu-2',
      engine_url: 'http://gpu-2:30000',
      kv_events_endpoint: 'tcp://gpu-2:5557',
      label: '',
      enabled: false,
      policy: 'certified_commit',
      base_profile_json: profile,
      slo_override: { ttft_per_token_ms: 0, tpot_ms: 25.5 },
      expected_epoch: '10',
      expected_revision: 3,
      password: 'test-only',
    });
  });

  it('permits engine edits for unlinked instances and requires an explicit TCP endpoint in strict mode', async () => {
    snapshot.kv_endpoint_required = true;
    snapshot.instances = [stopped];
    show();
    fireEvent.click(await screen.findByRole('button', { name: 'Edit' }));
    expect(screen.getByLabelText('SGLang Engine URL')).not.toHaveAttribute('readonly');
    change('SGLang Engine URL', 'https://example.org');
    const kv = screen.getByLabelText('ZMQ KV Events Endpoint');
    expect(kv).toBeRequired();
    fireEvent.click(button('Save changes'));
    expect(writes()).toHaveLength(0);
    change('ZMQ KV Events Endpoint', 'http://example.org:5557');
    expect(kv).toBeInvalid();
    change('ZMQ KV Events Endpoint', 'tcp://example.org:5557');
    fireEvent.click(button('Save changes'));
    await waitFor(() => expect(writes()).toHaveLength(1));
    expect(body()).toMatchObject({
      engine_url: 'https://example.org',
      kv_events_endpoint: 'tcp://example.org:5557',
    });
  });

  it('keeps the original edit version across polling and preserves the draft on conflict', async () => {
    show();
    fireEvent.click(await screen.findByRole('button', { name: 'Edit' }));
    expect(screen.getByLabelText('Instance ID')).toHaveAttribute('readonly');
    expect(screen.getByLabelText('SGLang Engine URL')).toHaveAttribute('readonly');
    expect(screen.getByText(/Unlink all routes/)).toBeVisible();
    expect(screen.getByLabelText('ZMQ KV Events Endpoint')).not.toBeRequired();
    chooseValue(screen.getByLabelText('Policy'), 'certified_commit');
    change('TTFT fixed (ms)', '');
    snapshot = {
      ...snapshot,
      epoch: '12',
      revision: 1,
      instances: [{ ...instance, label: 'Newer' }],
    };
    await client.invalidateQueries({ queryKey: nimbusInstancesQuery.queryKey });
    await screen.findByRole('heading', { name: 'Newer' });
    request.mockResolvedValueOnce(
      Response.json({ detail: 'Nimbus settings changed.' }, { status: 409 }),
    );
    fireEvent.click(button('Save changes'));
    expect(await screen.findByRole('alert')).toHaveTextContent('Nimbus settings changed.');
    expect(screen.getByLabelText('Label')).toHaveValue('GPU One');
    expect(writes()[0][1]).toBe(`${path}/gpu-1`);
    expect(writes()[0][2]?.method).toBe('PUT');
    expect(body()).toEqual({
      engine_url: instance.engine_url,
      kv_events_endpoint: null,
      label: instance.label,
      enabled: true,
      policy: 'certified_commit',
      base_profile_json: profile,
      slo_override: null,
      expected_epoch: '10',
      expected_revision: 3,
    });
  });
});
