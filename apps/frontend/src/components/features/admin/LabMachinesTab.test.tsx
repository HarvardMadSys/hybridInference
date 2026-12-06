// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { LabMachine, LabMachines } from '@/lib/api/batches';
import {
  checkLabel,
  checkStatusUrl,
  LAB_REFRESH_MS,
  LabMachinesTab,
  readStatus,
} from './LabMachinesTab';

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

function panel(id: string) {
  return screen.getByTestId(`lab-machine-${id}`);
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

  it('shows the switches, the routes with why batch work may not use one, and the batch requests', async () => {
    vi.mocked(getLabMachines).mockResolvedValue(machines());
    render(<LabMachinesTab />);

    const global = await screen.findByRole('switch', { name: 'Use lab machines for batch work' });
    expect(global).toHaveAttribute('aria-checked', 'true');

    const boxA = panel('box-a');
    expect(within(boxA).getByRole('heading', { name: 'Box A GPUs 2-3' })).toBeInTheDocument();
    expect(within(boxA).getByText('Taking batch work')).toBeInTheDocument();
    expect(within(boxA).getByRole('switch', { name: 'Batch work on box-a' })).toHaveAttribute(
      'aria-checked',
      'true',
    );
    expect(
      within(boxA).getByText('http://host.docker.internal:8006/admin/status'),
    ).toBeInTheDocument();

    const allowed = within(boxA).getByTestId('lab-route-alia-40b-instruct-alia-lab');
    expect(within(allowed).getByText('Allowed')).toBeInTheDocument();
    const stopped = within(boxA).getByTestId('lab-route-sarvam-105b-sarvam-lab');
    expect(within(stopped).getByText('Not allowed')).toBeInTheDocument();
    expect(
      within(stopped).getByText('batch work is stopped on it under Routing'),
    ).toBeInTheDocument();

    const alia = within(boxA).getByTestId('lab-batch-alia-40b-instruct');
    expect(within(alia).getByText('55,000')).toBeInTheDocument();
    expect(within(alia).getByText('12')).toBeInTheDocument();
  });

  it('shows the proxy’s engines and GPUs, with counts only', async () => {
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

    expect(screen.getByText('box-a-batch')).toBeInTheDocument();
    expect(screen.getByText(/It starts batch engines\./)).toBeInTheDocument();

    const ready = screen.getByTestId('lab-engine-alia-40b-instruct');
    expect(within(ready).getByText('ready')).toBeInTheDocument();
    expect(within(ready).getByText('Batch, preemptible')).toBeInTheDocument();
    expect(within(ready).getByText('active 3 s ago')).toBeInTheDocument();
    const preempted = screen.getByTestId('lab-engine-sarvam-105b');
    expect(within(preempted).getByText('Another process started on its GPUs')).toBeInTheDocument();
    expect(within(preempted).getByText('10 min ago')).toBeInTheDocument();
    expect(
      within(screen.getByTestId('lab-engine-llama-3.3-70b')).getByText('Interactive'),
    ).toBeInTheDocument();

    const clean = screen.getByTestId('lab-gpu-2');
    expect(within(clean).getByText('80 / 140 GiB')).toBeInTheDocument();
    expect(within(clean).getByText('None')).toBeInTheDocument();
    expect(within(clean).getByText('since 20 min ago')).toBeInTheDocument();
    const used = screen.getByTestId('lab-gpu-3');
    expect(within(used).getByText('2 processes')).toBeInTheDocument();
    expect(within(used).getByText('Held')).toBeInTheDocument();

    expect(screen.queryByText(/alice/)).not.toBeInTheDocument();
    expect(screen.queryByText(/4242/)).not.toBeInTheDocument();
  });

  it('shows a status that could not be read in a notice', async () => {
    vi.mocked(getLabMachines).mockResolvedValue(
      machines({ machines: [machine({ status: null, status_error: 'connection refused' })] }),
    );
    render(<LabMachinesTab />);
    expect(
      await screen.findByText("Could not read the proxy's status: connection refused"),
    ).toBeInTheDocument();
    expect(screen.queryByText('Engines')).not.toBeInTheDocument();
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
    expect(await screen.findByText(/The proxy refuses batch engines although/)).toBeInTheDocument();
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
    expect(within(boxB).getByText('Not configured')).toBeInTheDocument();
    expect(within(boxB).getByText('the machine is not configured')).toBeInTheDocument();
    expect(within(boxB).queryByRole('button', { name: 'Remove' })).not.toBeInTheDocument();
    expect(
      within(boxB).getByText('No status URL: set one to see the proxy’s engines and GPUs here.'),
    ).toBeInTheDocument();

    fireEvent.click(within(boxB).getByRole('button', { name: 'Configure' }));
    const form = within(boxB).getByRole('form', { name: 'Settings of box-b' });
    fireEvent.change(within(form).getByLabelText('Label'), {
      target: { value: '  Box B GPUs 0-1 ' },
    });
    fireEvent.change(within(form).getByLabelText('Status URL'), {
      target: { value: 'http://host.docker.internal:8016/admin/status' },
    });
    fireEvent.click(within(form).getByRole('button', { name: 'Configure' }));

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
    fireEvent.click(await screen.findByRole('switch', { name: 'Use lab machines for batch work' }));

    const dialog = screen.getByRole('dialog', { name: 'Stop batch work on every lab machine?' });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Keep running' }));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(setLabMachinesEnabled).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('switch', { name: 'Use lab machines for batch work' }));
    vi.mocked(getLabMachines).mockResolvedValue(machines({ enabled: false }));
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Turn off' }));
    await waitFor(() => expect(setLabMachinesEnabled).toHaveBeenCalledWith(false));
    await waitFor(() =>
      expect(
        screen.getByRole('switch', { name: 'Use lab machines for batch work' }),
      ).toHaveAttribute('aria-checked', 'false'),
    );
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(within(panel('box-a')).getByText('On, lab machines off')).toBeInTheDocument();
    expect(
      within(panel('box-a')).getByText(
        'lab machines are off; batch work is stopped on it under Routing',
      ),
    ).toBeInTheDocument();
  });

  it('turns lab machines on without asking', async () => {
    vi.mocked(getLabMachines).mockResolvedValue(machines({ enabled: false }));
    render(<LabMachinesTab />);
    fireEvent.click(await screen.findByRole('switch', { name: 'Use lab machines for batch work' }));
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
    const boxA = await screen.findByTestId('lab-machine-box-a');
    expect(within(boxA).getByText('Off')).toBeInTheDocument();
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
    fireEvent.click(await screen.findByRole('switch', { name: 'Use lab machines for batch work' }));
    expect(await screen.findByText('gateway refused')).toBeInTheDocument();
  });

  it('asks before removing a machine’s settings', async () => {
    vi.mocked(getLabMachines).mockResolvedValue(machines());
    render(<LabMachinesTab />);
    const boxA = await screen.findByTestId('lab-machine-box-a');
    fireEvent.click(within(boxA).getByRole('button', { name: 'Remove' }));
    const dialog = screen.getByRole('dialog', {
      name: 'Remove the settings of Box A GPUs 2-3?',
    });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Remove' }));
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

    const global = screen.getByRole('switch', { name: 'Use lab machines for batch work' });
    expect(global).toBeDisabled();
    const boxA = panel('box-a');
    expect(within(boxA).getByText('Settings not read')).toBeInTheDocument();
    expect(within(boxA).queryByText('Not configured')).not.toBeInTheDocument();
    expect(within(boxA).queryByText(/has no settings for it/)).not.toBeInTheDocument();
    expect(
      within(screen.getByTestId('lab-route-alia-40b-instruct-alia-lab')).getByText(
        'the gateway could not read the lab machine settings',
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
    expect(within(boxA).getByRole('button', { name: 'Remove' })).toBeEnabled();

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
    expect(within(form).getByRole('button', { name: 'Configure' })).toBeDisabled();
    fireEvent.submit(form);
    expect(saveLabMachine).not.toHaveBeenCalled();
    // Cancel still works.
    fireEvent.click(within(form).getByRole('button', { name: 'Cancel' }));
    expect(within(boxA).queryByRole('form')).not.toBeInTheDocument();
  });

  it('shows a dash for batch counts the gateway could not read', async () => {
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
    const alia = await screen.findByTestId('lab-batch-alia-40b-instruct');
    expect(within(alia).getAllByText('—')).toHaveLength(2);
    expect(
      screen.getByText('The gateway could not count the batch requests just now.'),
    ).toBeInTheDocument();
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
    expect(within(panel('box-a')).getByText('Taking batch work')).toBeInTheDocument();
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

  it('reads only an object as a status', () => {
    expect(readStatus(null)).toBeNull();
    expect(readStatus([1, 2])).toBeNull();
    expect(readStatus('ok')).toBeNull();
    expect(readStatus({})).toEqual({
      proxy: null,
      preemptibleEnabled: null,
      time: null,
      gpus: [],
      engines: [],
    });
  });
});
