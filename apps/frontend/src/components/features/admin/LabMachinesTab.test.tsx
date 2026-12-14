// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { LabMachine, LabMachines } from '@/lib/api/batches';
import { checkLabel, checkStatusUrl, LAB_REFRESH_MS, LabMachinesTab } from './LabMachinesTab';

vi.mock('@/lib/api/batches', () => ({
  getLabMachines: vi.fn(),
  setLabMachinesEnabled: vi.fn(),
  saveLabMachine: vi.fn(),
  deleteLabMachine: vi.fn(),
}));

import {
  deleteLabMachine,
  getLabMachines,
  saveLabMachine,
  setLabMachinesEnabled,
} from '@/lib/api/batches';

const NOW = 1_800_000_000;
const iso = (epoch: number) => new Date(epoch * 1000).toISOString();

function machine(overrides: Partial<LabMachine> = {}): LabMachine {
  return {
    id: 'box-a',
    label: 'Box A GPUs 2-3',
    enabled: true,
    configured: true,
    status_url: 'http://host.docker.internal:8006/admin/status',
    routes: [
      {
        model_id: 'alia-40b-instruct',
        route_id: 'alia-lab',
        base_url: 'http://localhost:18006/v1',
        batch_allowed: true,
        batch_choice: null,
      },
      {
        model_id: 'sarvam-105b',
        route_id: 'sarvam-lab',
        base_url: 'http://localhost:18006/v1',
        batch_allowed: false,
        batch_choice: false,
      },
    ],
    batch: [
      { model_id: 'alia-40b-instruct', queued: 55_000, running: 12 },
      { model_id: 'sarvam-105b', queued: 30_000, running: 0 },
    ],
    status: {
      proxy: 'box-a-batch',
      preemptible_enabled: true,
      time: iso(NOW - 5),
      gpus: [
        {
          index: 2,
          memory_used_mib: 81_920,
          memory_total_mib: 143_771,
          foreign_processes: 0,
          held: false,
          clean_since: iso(NOW - 1200),
        },
        {
          index: 3,
          memory_used_mib: 512,
          memory_total_mib: 143_771,
          foreign_processes: 2,
          held: true,
          clean_since: null,
        },
      ],
      backends: [
        {
          model: 'alia-40b-instruct',
          preemptible: true,
          state: 'ready',
          gpus: [2],
          in_flight: 12,
          last_activity: iso(NOW - 3),
          preempted: null,
        },
        {
          model: 'sarvam-105b',
          preemptible: true,
          state: 'stopped',
          gpus: [],
          in_flight: 0,
          last_activity: null,
          preempted: { reason: 'foreign_process', at: iso(NOW - 600) },
        },
        {
          model: 'llama-3.3-70b',
          preemptible: false,
          state: 'stopped',
          gpus: [],
          in_flight: 0,
          last_activity: null,
          preempted: null,
        },
      ],
    },
    status_error: null,
    ...overrides,
  };
}

function machines(overrides: Partial<LabMachines> = {}): LabMachines {
  return { enabled: true, ready: true, machines: [machine()], ...overrides };
}

const GLOBAL = 'Batch work on lab machines';

function panel(id: string) {
  return screen.getByTestId(`lab-machine-${id}`);
}

function headline(id: string) {
  return screen.getByTestId(`lab-state-${id}`);
}

describe('LabMachinesTab', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.spyOn(Date, 'now').mockReturnValue(NOW * 1000);
    vi.mocked(setLabMachinesEnabled).mockResolvedValue({ proxy_sync: [] });
    vi.mocked(saveLabMachine).mockResolvedValue({ proxy_sync: [] });
    vi.mocked(deleteLabMachine).mockResolvedValue({ proxy_sync: [] });
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it('shows the switches, what the machine runs, the routes with why batch work may not use one, and what waits', async () => {
    vi.mocked(getLabMachines).mockResolvedValue(machines());
    render(<LabMachinesTab />);

    const global = await screen.findByRole('switch', { name: GLOBAL });
    expect(global).toHaveAttribute('aria-checked', 'true');
    expect(
      screen.getByText('Each machine switched on below may take batch work.'),
    ).toBeInTheDocument();
    expect(screen.getByText('Updated just now')).toBeInTheDocument();

    const boxA = panel('box-a');
    expect(within(boxA).getByRole('heading', { name: 'Box A GPUs 2-3' })).toBeInTheDocument();
    // Its batch engine's requests in flight, not the model's on every route.
    expect(within(headline('box-a')).getByText('Running 12 batch requests')).toBeInTheDocument();
    expect(within(headline('box-a')).getByText('for alia-40b-instruct')).toBeInTheDocument();
    expect(within(boxA).getByRole('switch', { name: 'Batch work on box-a' })).toHaveAttribute(
      'aria-checked',
      'true',
    );
    expect(
      within(boxA).getByText('http://host.docker.internal:8006/admin/status'),
    ).toBeInTheDocument();
    expect(within(boxA).queryByText(/Status URL/)).not.toBeInTheDocument();

    const allowed = within(boxA).getByTestId('lab-route-alia-40b-instruct-alia-lab');
    expect(within(allowed).getByText('Allowed')).toBeInTheDocument();
    const stopped = within(boxA).getByTestId('lab-route-sarvam-105b-sarvam-lab');
    expect(within(stopped).getByText('Not allowed')).toBeInTheDocument();
    expect(
      within(stopped).getByText('batch work is stopped on it under Routing'),
    ).toBeInTheDocument();

    // One line under the headline; the refused route's model never comes here,
    // and the model's running count is on every route, so the card leaves both out.
    expect(within(boxA).getByTestId('lab-waiting-box-a')).toHaveTextContent(
      /^55,000 batch requests wait for alia-40b-instruct \(on all its routes\)$/,
    );
    expect(within(boxA).queryByText(/30,000/)).not.toBeInTheDocument();
  });

  it('shows the proxy’s engines and one line per GPU, with counts only', async () => {
    const status = machine().status!;
    vi.mocked(getLabMachines).mockResolvedValue(
      machines({
        machines: [
          machine({
            // Fields the page does not know are never shown.
            status: { ...status, owner: 'alice', pids: [4242] } as LabMachine['status'],
          }),
        ],
      }),
    );
    render(<LabMachinesTab />);
    await screen.findByTestId('lab-machine-box-a');

    // The proxy's own name is not worth a line.
    expect(screen.queryByText(/box-a-batch/)).not.toBeInTheDocument();

    const ready = screen.getByTestId('lab-engine-alia-40b-instruct');
    expect(within(ready).getByText('Ready')).toBeInTheDocument();
    expect(within(ready).getByText('12')).toBeInTheDocument();
    const preempted = screen.getByTestId('lab-engine-sarvam-105b');
    expect(within(preempted).getByText('Stopped')).toBeInTheDocument();
    expect(
      within(preempted).getByText(
        'Gave its GPUs back 10 min ago: another process started on its GPUs',
      ),
    ).toBeInTheDocument();
    // A stopped interactive engine takes no GPU, so it is left out.
    expect(screen.queryByTestId('lab-engine-llama-3.3-70b')).not.toBeInTheDocument();

    const batch = screen.getByTestId('lab-gpu-2');
    expect(within(batch).getByText('Batch engine alia-40b-instruct')).toBeInTheDocument();
    expect(within(batch).getByText('80 of 140 GiB')).toBeInTheDocument();
    const used = screen.getByTestId('lab-gpu-3');
    expect(within(used).getByText('1 of 140 GiB')).toBeInTheDocument();
    expect(
      within(used).getByText('Held by a lab member · used by 2 other processes'),
    ).toBeInTheDocument();

    expect(screen.queryByText(/alice/)).not.toBeInTheDocument();
    expect(screen.queryByText(/4242/)).not.toBeInTheDocument();
  });

  it('says once in the headline that the status could not be read', async () => {
    vi.mocked(getLabMachines).mockResolvedValue(
      machines({ machines: [machine({ status: null, status_error: 'connection refused' })] }),
    );
    render(<LabMachinesTab />);
    await screen.findByTestId('lab-machine-box-a');
    expect(within(headline('box-a')).getByText('Status unavailable')).toBeInTheDocument();
    expect(
      screen.getAllByText("Could not read its proxy's status: connection refused"),
    ).toHaveLength(1);
    expect(screen.queryByText('Engines')).not.toBeInTheDocument();
  });

  it('still shows a status error on a machine that is off', async () => {
    vi.mocked(getLabMachines).mockResolvedValue(
      machines({
        machines: [machine({ enabled: false, status: null, status_error: 'connection refused' })],
      }),
    );
    render(<LabMachinesTab />);
    await screen.findByTestId('lab-machine-box-a');
    expect(within(headline('box-a')).getByText('Off')).toBeInTheDocument();
    expect(
      screen.getByText("Could not read its proxy's status: connection refused"),
    ).toBeInTheDocument();
  });

  it('says in each machine’s headline what it does now', async () => {
    const route = machine().routes[0];
    const engine = machine().status!.backends![0];
    const box = (id: string, queued: number, backend: Partial<typeof engine> | null) =>
      machine({
        id,
        label: null,
        routes: [route],
        batch: [{ model_id: route.model_id, queued, running: 0 }],
        status:
          backend === null
            ? null
            : { ...machine().status!, gpus: [], backends: [{ ...engine, ...backend }] },
        status_url: backend === null ? null : machine().status_url,
      });
    vi.mocked(getLabMachines).mockResolvedValue(
      machines({
        machines: [
          box('box-idle', 0, { in_flight: 0 }),
          box('box-starting', 40, { in_flight: 0, state: 'starting' }),
          box('box-preempted', 40, {
            in_flight: 0,
            state: 'stopped',
            gpus: [],
            preempted: { reason: 'gpu_held', at: iso(NOW - 300) },
          }),
          box('box-waiting', 1192, { in_flight: 0 }),
          box('box-blind', 40, null),
        ],
      }),
    );
    render(<LabMachinesTab />);
    await screen.findByTestId('lab-machine-box-idle');

    expect(headline('box-idle')).toHaveTextContent('IdleNo batch request waits for its models');
    // Nothing waits, so the card has no waiting line.
    expect(screen.queryByTestId('lab-waiting-box-idle')).not.toBeInTheDocument();
    expect(within(headline('box-starting')).getByText('Starting its engine')).toBeInTheDocument();
    expect(screen.getByTestId('lab-waiting-box-starting')).toHaveTextContent(
      '40 batch requests wait for alia-40b-instruct (on all its routes)',
    );
    expect(headline('box-preempted')).toHaveTextContent(
      'Gave its GPUs backPreempted 5 min ago: a lab member held its GPUs',
    );
    expect(
      within(headline('box-waiting')).getByText('No batch request running'),
    ).toBeInTheDocument();
    expect(
      within(headline('box-waiting')).getByText(
        '1,192 batch requests wait for alia-40b-instruct (on all its routes)',
      ),
    ).toBeInTheDocument();
    // The headline says it, so no line repeats it.
    expect(screen.queryByTestId('lab-waiting-box-waiting')).not.toBeInTheDocument();
    expect(within(headline('box-waiting')).getByRole('link', { name: 'Models →' })).toHaveAttribute(
      'href',
      '/dashboard/admin/batches/models',
    );
    expect(headline('box-blind')).toHaveTextContent(
      'Status unavailableIt has no status URL, so what it runs is not shown',
    );
  });

  it('survives a status of the wrong shape', async () => {
    vi.mocked(getLabMachines).mockResolvedValue(
      machines({
        machines: [
          machine({
            status: {
              gpus: 'none',
              backends: [null, 7, { model: 'ok-model', gpus: ['x', 1], state: 3 }],
            } as unknown as LabMachine['status'],
          }),
        ],
      }),
    );
    render(<LabMachinesTab />);
    const engine = await screen.findByTestId('lab-engine-ok-model');
    expect(within(engine).getByText('unknown')).toBeInTheDocument();
    expect(within(engine).getByText('1')).toBeInTheDocument();
    expect(screen.getByText('The proxy reports no GPU.')).toBeInTheDocument();
  });

  it('says when the proxy disagrees with the switches', async () => {
    const status = { ...machine().status!, preemptible_enabled: false };
    vi.mocked(getLabMachines).mockResolvedValue(machines({ machines: [machine({ status })] }));
    render(<LabMachinesTab />);
    await screen.findByTestId('lab-machine-box-a');
    expect(within(headline('box-a')).getByText('Refusing batch work')).toBeInTheDocument();
    expect(
      within(headline('box-a')).getByText(/Its proxy refuses batch engines/),
    ).toBeInTheDocument();
  });

  it('says when the proxy still takes batch engines on a machine that is off', async () => {
    vi.mocked(getLabMachines).mockResolvedValue(
      machines({ machines: [machine({ enabled: false })] }),
    );
    render(<LabMachinesTab />);
    expect(
      await screen.findByText(/Its proxy still accepts batch engines although/),
    ).toBeInTheDocument();
  });

  it('marks a machine only routes name as not configured, and configures it switched off', async () => {
    const unconfigured = machine({
      id: 'box-b',
      label: null,
      enabled: false,
      configured: false,
      status_url: null,
      routes: [
        {
          model_id: 'apertus-v1.5-8b',
          route_id: 'apertus-lab',
          base_url: 'http://localhost:18016/v1',
          batch_allowed: false,
          batch_choice: null,
        },
      ],
      batch: [],
      status: null,
    });
    vi.mocked(getLabMachines).mockResolvedValue(machines({ machines: [unconfigured] }));
    render(<LabMachinesTab />);

    const boxB = await screen.findByTestId('lab-machine-box-b');
    expect(within(headline('box-b')).getByText('Not configured')).toBeInTheDocument();
    // Not configured: no status URL line at all.
    expect(within(boxB).queryByText('No status URL')).not.toBeInTheDocument();
    expect(within(headline('box-b')).getByText(/has no settings for it/)).toBeInTheDocument();
    // The headline says why; the route does not repeat it.
    expect(
      within(screen.getByTestId('lab-route-apertus-v1.5-8b-apertus-lab')).getByText(
        'Off with the machine',
      ),
    ).toBeInTheDocument();
    expect(within(boxB).queryByRole('button', { name: 'Forget settings' })).not.toBeInTheDocument();

    fireEvent.click(within(boxB).getByRole('button', { name: 'Configure' }));
    const form = within(boxB).getByRole('form', { name: 'Settings of box-b' });
    fireEvent.change(within(form).getByLabelText('Label'), {
      target: { value: '  Box B GPUs 0-1 ' },
    });
    fireEvent.change(within(form).getByLabelText('Status URL'), {
      target: { value: 'http://host.docker.internal:8016/admin/status' },
    });
    expect(within(form).getByText('It stays off until you switch it on.')).toBeInTheDocument();
    fireEvent.click(within(form).getByRole('button', { name: 'Save' }));

    await waitFor(() =>
      expect(saveLabMachine).toHaveBeenCalledWith('box-b', {
        enabled: false,
        label: 'Box B GPUs 0-1',
        status_url: 'http://host.docker.internal:8016/admin/status',
      }),
    );
    await waitFor(() => expect(within(boxB).queryByRole('form')).not.toBeInTheDocument());
    expect(getLabMachines).toHaveBeenCalledTimes(2);
  });

  it('refuses a status URL that is not http(s) or carries a password', async () => {
    vi.mocked(getLabMachines).mockResolvedValue(machines());
    render(<LabMachinesTab />);
    const boxA = await screen.findByTestId('lab-machine-box-a');
    fireEvent.click(within(boxA).getByRole('button', { name: 'Edit' }));
    const form = within(boxA).getByRole('form', { name: 'Settings of box-a' });
    const url = within(form).getByLabelText('Status URL');
    const save = within(form).getByRole('button', { name: 'Save' });

    fireEvent.change(url, { target: { value: 'ftp://host/status' } });
    expect(within(form).getByRole('alert')).toHaveTextContent('http:// or https://');
    expect(save).toBeDisabled();

    fireEvent.change(url, { target: { value: 'http://user:secret@host:8006/admin/status' } });
    expect(within(form).getByRole('alert')).toHaveTextContent('user name and password');
    expect(save).toBeDisabled();

    fireEvent.change(url, { target: { value: '' } });
    expect(save).toBeEnabled();
    fireEvent.click(save);
    await waitFor(() =>
      expect(saveLabMachine).toHaveBeenCalledWith('box-a', {
        enabled: true,
        label: 'Box A GPUs 2-3',
        status_url: null,
      }),
    );
  });

  it('keeps the editor open with the error when saving fails', async () => {
    vi.mocked(getLabMachines).mockResolvedValue(machines());
    vi.mocked(saveLabMachine).mockRejectedValueOnce(new Error('status_url is refused'));
    render(<LabMachinesTab />);
    const boxA = await screen.findByTestId('lab-machine-box-a');
    fireEvent.click(within(boxA).getByRole('button', { name: 'Edit' }));
    const form = within(boxA).getByRole('form', { name: 'Settings of box-a' });
    fireEvent.click(within(form).getByRole('button', { name: 'Save' }));
    expect(await within(form).findByText('status_url is refused')).toBeInTheDocument();
    expect(within(boxA).getByRole('form')).toBeInTheDocument();
  });

  it('asks before turning lab machines off, and writes nothing when cancelled', async () => {
    vi.mocked(getLabMachines).mockResolvedValue(machines());
    render(<LabMachinesTab />);
    fireEvent.click(await screen.findByRole('switch', { name: GLOBAL }));

    const dialog = screen.getByRole('dialog', { name: 'Stop batch work on every lab machine?' });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Keep running' }));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(setLabMachinesEnabled).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('switch', { name: GLOBAL }));
    vi.mocked(getLabMachines).mockResolvedValue(machines({ enabled: false }));
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Turn off' }));
    await waitFor(() => expect(setLabMachinesEnabled).toHaveBeenCalledWith(false));
    await waitFor(() =>
      expect(screen.getByRole('switch', { name: GLOBAL })).toHaveAttribute('aria-checked', 'false'),
    );
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(
      screen.getByText('No lab machine takes batch work, whatever its own switch.'),
    ).toBeInTheDocument();
    const boxA = panel('box-a');
    expect(within(headline('box-a')).getByText('Off for all machines')).toBeInTheDocument();
    expect(
      within(headline('box-a')).getByText('55,000 batch requests wait for alia-40b-instruct'),
    ).toBeInTheDocument();
    // Its own switch stays as set, marked as overridden.
    expect(within(boxA).getByText('Batch work (overridden)')).toBeInTheDocument();
    expect(within(boxA).getByRole('switch', { name: 'Batch work on box-a' })).toHaveAttribute(
      'aria-checked',
      'true',
    );
    // Only the route's own reason, not the switch every route shares.
    expect(
      within(screen.getByTestId('lab-route-sarvam-105b-sarvam-lab')).getByText(
        'batch work is stopped on it under Routing',
      ),
    ).toBeInTheDocument();
  });

  it('turns lab machines on without asking', async () => {
    vi.mocked(getLabMachines).mockResolvedValue(machines({ enabled: false }));
    render(<LabMachinesTab />);
    fireEvent.click(await screen.findByRole('switch', { name: GLOBAL }));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    await waitFor(() => expect(setLabMachinesEnabled).toHaveBeenCalledWith(true));
  });

  it('asks before turning a machine off, and keeps its label and status URL', async () => {
    vi.mocked(getLabMachines).mockResolvedValue(machines());
    render(<LabMachinesTab />);
    const boxA = await screen.findByTestId('lab-machine-box-a');
    fireEvent.click(within(boxA).getByRole('switch', { name: 'Batch work on box-a' }));

    const dialog = screen.getByRole('dialog', { name: 'Stop batch work on Box A GPUs 2-3?' });
    expect(saveLabMachine).not.toHaveBeenCalled();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Turn off' }));
    await waitFor(() =>
      expect(saveLabMachine).toHaveBeenCalledWith('box-a', {
        enabled: false,
        label: 'Box A GPUs 2-3',
        status_url: 'http://host.docker.internal:8006/admin/status',
      }),
    );
  });

  it('turns a machine on without asking', async () => {
    vi.mocked(getLabMachines).mockResolvedValue(
      machines({ machines: [machine({ enabled: false })] }),
    );
    render(<LabMachinesTab />);
    await screen.findByTestId('lab-machine-box-a');
    const boxA = panel('box-a');
    // Off, and what that keeps waiting: why Batches shows them waiting for lab machines.
    expect(headline('box-a')).toHaveTextContent(
      /^Off55,000 batch requests wait for alia-40b-instruct$/,
    );
    expect(screen.queryByTestId('lab-waiting-box-a')).not.toBeInTheDocument();
    fireEvent.click(within(boxA).getByRole('switch', { name: 'Batch work on box-a' }));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    await waitFor(() =>
      expect(saveLabMachine).toHaveBeenCalledWith('box-a', {
        enabled: true,
        label: 'Box A GPUs 2-3',
        status_url: 'http://host.docker.internal:8006/admin/status',
      }),
    );
  });

  it('warns when a proxy could not be told about the change', async () => {
    vi.mocked(getLabMachines).mockResolvedValue(
      machines({ machines: [machine({ enabled: false })] }),
    );
    vi.mocked(saveLabMachine).mockResolvedValue({
      proxy_sync: [{ machine: 'box-a', ok: false, error: 'timed out after 10 s' }],
    });
    render(<LabMachinesTab />);
    fireEvent.click(await screen.findByRole('switch', { name: 'Batch work on box-a' }));

    const warning = await screen.findByText(/could not tell every proxy/);
    const notice = warning.closest('div') as HTMLElement;
    expect(within(notice).getByText(/timed out after 10 s/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Dismiss' }));
    expect(screen.queryByText(/could not tell every proxy/)).not.toBeInTheDocument();
  });

  it('shows a failed direct write', async () => {
    vi.mocked(getLabMachines).mockResolvedValue(machines({ enabled: false }));
    vi.mocked(setLabMachinesEnabled).mockRejectedValueOnce(new Error('gateway refused'));
    render(<LabMachinesTab />);
    fireEvent.click(await screen.findByRole('switch', { name: GLOBAL }));
    expect(await screen.findByText('gateway refused')).toBeInTheDocument();
  });

  it('asks before forgetting a machine’s settings', async () => {
    vi.mocked(getLabMachines).mockResolvedValue(machines());
    render(<LabMachinesTab />);
    const boxA = await screen.findByTestId('lab-machine-box-a');
    fireEvent.click(within(boxA).getByRole('button', { name: 'Forget settings' }));
    const dialog = screen.getByRole('dialog', {
      name: 'Forget the settings of Box A GPUs 2-3?',
    });
    expect(within(dialog).getByText(/stays listed here/)).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Forget settings' }));
    await waitFor(() => expect(deleteLabMachine).toHaveBeenCalledWith('box-a'));
  });

  it('says when the gateway could not read the switches, and offers no write until it can', async () => {
    // Unread, the gateway sends its blank stand-in: off, and nothing configured.
    const blank = machine({
      label: null,
      enabled: false,
      configured: false,
      status_url: null,
      status: null,
      routes: [{ ...machine().routes[0], batch_allowed: false }],
    });
    vi.mocked(getLabMachines).mockResolvedValue(
      machines({ ready: false, enabled: false, machines: [blank] }),
    );
    render(<LabMachinesTab />);
    expect(
      await screen.findByText(/could not read the lab machine settings, so every lab machine/),
    ).toBeInTheDocument();

    const global = screen.getByRole('switch', { name: GLOBAL });
    expect(global).toBeDisabled();
    const boxA = panel('box-a');
    expect(within(headline('box-a')).getByText('Settings not read')).toBeInTheDocument();
    expect(within(boxA).queryByText('Not configured')).not.toBeInTheDocument();
    expect(within(boxA).queryByText(/has no settings for it/)).not.toBeInTheDocument();
    expect(within(boxA).queryByText('Batch work (overridden)')).not.toBeInTheDocument();
    // Said once, at the top and in the headline; the route does not repeat it.
    expect(
      within(screen.getByTestId('lab-route-alia-40b-instruct-alia-lab')).getByText(
        'Off with the machine',
      ),
    ).toBeInTheDocument();
    const toggle = within(boxA).getByRole('switch', { name: 'Batch work on box-a' });
    const configure = within(boxA).getByRole('button', { name: 'Configure' });
    expect(toggle).toBeDisabled();
    expect(configure).toBeDisabled();

    fireEvent.click(global);
    fireEvent.click(toggle);
    fireEvent.click(configure);
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(within(boxA).queryByRole('form')).not.toBeInTheDocument();
    expect(setLabMachinesEnabled).not.toHaveBeenCalled();
    expect(saveLabMachine).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: 'Refresh' })).toBeEnabled();
  });

  it('blocks saving an open editor once the gateway can no longer read the switches', async () => {
    vi.mocked(getLabMachines).mockResolvedValue(machines());
    render(<LabMachinesTab />);
    const boxA = await screen.findByTestId('lab-machine-box-a');
    fireEvent.click(within(boxA).getByRole('button', { name: 'Edit' }));
    expect(within(boxA).getByRole('button', { name: 'Forget settings' })).toBeEnabled();

    vi.mocked(getLabMachines).mockResolvedValue(
      machines({
        ready: false,
        enabled: false,
        machines: [machine({ label: null, enabled: false, configured: false, status_url: null })],
      }),
    );
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await waitFor(() => expect(within(boxA).getByText('Settings not read')).toBeInTheDocument());

    const form = within(boxA).getByRole('form', { name: 'Settings of box-a' });
    expect(within(form).getByText(/Saving waits until the gateway can read/)).toBeInTheDocument();
    expect(within(form).getByRole('button', { name: 'Save' })).toBeDisabled();
    fireEvent.submit(form);
    expect(saveLabMachine).not.toHaveBeenCalled();
    // Cancel still works.
    fireEvent.click(within(form).getByRole('button', { name: 'Cancel' }));
    expect(within(boxA).queryByRole('form')).not.toBeInTheDocument();
  });

  it('says when the gateway could not count the batch requests', async () => {
    vi.mocked(getLabMachines).mockResolvedValue(
      machines({
        machines: [
          machine({
            batch: [
              { model_id: 'alia-40b-instruct', queued: null, running: null },
              { model_id: 'sarvam-105b', queued: null, running: null },
            ],
          }),
        ],
      }),
    );
    render(<LabMachinesTab />);
    expect(await screen.findByTestId('lab-waiting-box-a')).toHaveTextContent(
      'The gateway could not count the batch requests waiting for alia-40b-instruct just now',
    );
    // The rest of the page still renders.
    expect(screen.getByRole('switch', { name: 'Batch work on box-a' })).toBeEnabled();
  });

  it('says why a route is refused when every switch is on and no choice is stored', async () => {
    vi.mocked(getLabMachines).mockResolvedValue(
      machines({
        machines: [
          machine({
            routes: [
              {
                model_id: 'sarvam-105b',
                route_id: 'sarvam-lab',
                base_url: null,
                batch_allowed: false,
                batch_choice: null,
              },
            ],
          }),
        ],
      }),
    );
    render(<LabMachinesTab />);
    const route = await screen.findByTestId('lab-route-sarvam-105b-sarvam-lab');
    expect(within(route).getByText('Not allowed')).toBeInTheDocument();
    expect(
      within(route).getByText(
        'its model is not routed with the fixed strategy, the only one under which lab routes take batch work',
      ),
    ).toBeInTheDocument();
  });

  it('says how a machine is added when there is none', async () => {
    vi.mocked(getLabMachines).mockResolvedValue(machines({ machines: [] }));
    render(<LabMachinesTab />);
    expect(await screen.findByText('No lab machine')).toBeInTheDocument();
  });

  it('shows a failed first load', async () => {
    vi.mocked(getLabMachines).mockRejectedValue(new Error('gateway away'));
    render(<LabMachinesTab />);
    expect(await screen.findByText('gateway away')).toBeInTheDocument();
  });

  it('reads the machines again every 15 seconds, and keeps the earlier state when that fails', async () => {
    vi.useFakeTimers();
    vi.mocked(getLabMachines)
      .mockResolvedValueOnce(machines())
      .mockRejectedValueOnce(new Error('gateway away'));
    render(<LabMachinesTab />);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(screen.getByTestId('lab-machine-box-a')).toBeInTheDocument();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(LAB_REFRESH_MS);
    });
    expect(getLabMachines).toHaveBeenCalledTimes(2);
    expect(screen.getByText(/Could not refresh \(gateway away\)/)).toBeInTheDocument();
    expect(screen.getByTestId('lab-machine-box-a')).toBeInTheDocument();
  });

  it('does not read while the page is hidden', async () => {
    vi.useFakeTimers();
    vi.mocked(getLabMachines).mockResolvedValue(machines());
    const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden');
    render(<LabMachinesTab />);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(LAB_REFRESH_MS * 2);
    });
    expect(getLabMachines).toHaveBeenCalledTimes(1);
    visibility.mockRestore();
  });

  it('keeps a half-typed status URL across a refresh', async () => {
    vi.mocked(getLabMachines).mockResolvedValue(machines());
    render(<LabMachinesTab />);
    const boxA = await screen.findByTestId('lab-machine-box-a');
    fireEvent.click(within(boxA).getByRole('button', { name: 'Edit' }));
    const url = within(boxA).getByLabelText('Status URL');
    fireEvent.change(url, { target: { value: 'http://new-host:8006/admin/status' } });
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await waitFor(() => expect(getLabMachines).toHaveBeenCalledTimes(2));
    expect(within(boxA).getByLabelText('Status URL')).toHaveValue(
      'http://new-host:8006/admin/status',
    );
  });
});

describe('lab machine checks', () => {
  it('accepts an empty or short label, and refuses a long one', () => {
    expect(checkLabel('   ')).toEqual({ ok: true, value: null });
    expect(checkLabel(' GPUs 0-1 ')).toEqual({ ok: true, value: 'GPUs 0-1' });
    expect(checkLabel('x'.repeat(81)).ok).toBe(false);
  });

  it('accepts only a full http(s) status URL without credentials', () => {
    expect(checkStatusUrl('')).toEqual({ ok: true, value: null });
    expect(checkStatusUrl(' https://proxy.example/admin/status ')).toEqual({
      ok: true,
      value: 'https://proxy.example/admin/status',
    });
    expect(checkStatusUrl('host:8006/admin/status').ok).toBe(false);
    expect(checkStatusUrl('file:///etc/passwd').ok).toBe(false);
    expect(checkStatusUrl('http://user@host/admin/status').ok).toBe(false);
    expect(checkStatusUrl(`http://host/${'a'.repeat(512)}`).ok).toBe(false);
  });
});
