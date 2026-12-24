// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from 'vitest';

vi.mock('@/lib/api/config', () => ({
  getLiveConfigStatus: vi.fn(),
}));

import { getLiveConfigStatus, type LiveConfigStatus as Status } from '@/lib/api/config';

import { LiveConfigStatus, describeInstance } from './LiveConfigStatus';

function instance(overrides: Record<string, unknown> = {}, report: Record<string, unknown> = {}) {
  return {
    instance_id: 'a1b2c3d4',
    this_process: false,
    build: 'abc123',
    host: 'backend-1',
    lifecycle: 'running',
    started_at: null,
    heartbeat_age_seconds: 3,
    stale: false,
    supports: true,
    status: {
      state: 'applied',
      epoch: 'e1',
      reconciled_revision: 42,
      checked_revision: 42,
      ...report,
    },
    ...overrides,
  };
}

function status(instances: ReturnType<typeof instance>[], active = true): Status {
  const registered = instances.filter((item) => item.lifecycle !== 'stopped');
  const live = registered.filter((item) => !item.stale);
  return {
    database: true,
    source: 'app_config',
    version: { epoch: 'e1', revision: 42 },
    this_instance: 'a1b2c3d4',
    stale_after_seconds: 60,
    read_ok: true,
    unknown_groups: [],
    groups: [
      {
        name: 'alerts.runtime',
        keys: ['SLACK_WEBHOOK_URL'],
        schema_version: 1,
        contract: active ? { active: true, schema_version: 1 } : null,
        coverage: {
          registered: registered.length,
          live: live.length,
          converged: live.filter(
            (item) =>
              item.status.epoch === 'e1' &&
              item.status.state === 'applied' &&
              item.status.reconciled_revision === 42,
          ).length,
          applying: 0,
          failed: 0,
          unsupported: 0,
          dormant: 0,
          unknown: registered.filter((item) => item.stale || item.status.epoch !== 'e1').length,
          stopped: instances.length - registered.length,
          verified: false,
        },
        instances,
        local: null,
      },
    ],
  };
}

beforeEach(() => {
  vi.mocked(getLiveConfigStatus).mockReset();
});

afterEach(() => {
  cleanup();
});

describe('LiveConfigStatus', () => {
  it('shows the saved version, the coverage and each process, and never claims coverage', async () => {
    vi.mocked(getLiveConfigStatus).mockResolvedValue(
      status([instance(), instance({ instance_id: 'e5f6', host: 'backend-2' })]),
    );
    render(<LiveConfigStatus groupName="alerts.runtime" />);
    expect(
      await screen.findByText('app_config / epoch e1 / revision 42', { exact: false }),
    ).toBeInTheDocument();
    expect(
      screen.getByText('Revision 42 applied on 2 of 2 reporting processes', { exact: false }),
    ).toBeInTheDocument();
    expect(screen.getByText(/Coverage is not verified/)).toBeInTheDocument();
    expect(screen.getAllByText('Applied')).toHaveLength(2);
    expect(screen.getByText(/Use Send test to check delivery/)).toBeInTheDocument();
  });

  it('separates missing heartbeats from live routing reports and hides stopped processes', async () => {
    const snapshot = status([
      instance({ instance_id: 'old', stale: true, heartbeat_age_seconds: 34200 }),
      instance({ instance_id: 'retired', lifecycle: 'stopped', stale: true }),
      instance({ instance_id: 'current' }),
      instance({ instance_id: 'pending' }, { epoch: 'old' }),
    ]);
    snapshot.groups[0].name = 'routing.runtime';
    snapshot.groups[0].version = snapshot.version;
    snapshot.version = { epoch: 'other', revision: 99 };
    vi.mocked(getLiveConfigStatus).mockResolvedValue(snapshot);
    render(<LiveConfigStatus groupName="routing.runtime" />);

    const live = (await screen.findByText(/Reporting processes/)).closest('details')!;
    expect(live).toHaveAttribute('open');
    expect(within(live).getByText('current')).toBeVisible();
    expect(within(live).getByText('Not reported yet')).toBeVisible();
    expect(screen.getByRole('status')).toHaveTextContent(
      'Revision 42 applied on 1 of 2 reporting processes. Unknown status on 1.',
    );
    expect(screen.getByRole('status')).toHaveTextContent(
      'No recent heartbeat from 1 of 3 registered processes.',
    );
    expect(screen.queryByText('retired')).not.toBeInTheDocument();
    const missing = screen.getByText('Missing heartbeats (1) — status unknown');
    expect(missing).toBeVisible();
    expect(missing.closest('details')).not.toHaveAttribute('open');
    fireEvent.click(missing);
    expect(await screen.findByText('old')).toBeVisible();
    expect(screen.getByText('9 h ago')).toBeVisible();
    expect(screen.getByText('Unknown — no heartbeat')).toBeVisible();
  });

  it('warns when all heartbeats are stale and moves recovered processes on refresh', async () => {
    vi.mocked(getLiveConfigStatus)
      .mockResolvedValueOnce(status([instance({ stale: true })]))
      .mockResolvedValueOnce(status([instance()]));
    const { rerender } = render(<LiveConfigStatus groupName="alerts.runtime" refreshKey={1} />);
    expect(await screen.findByText(/No recent heartbeats/)).toBeVisible();
    expect(screen.queryByText(/Revision 42 applied/)).not.toBeInTheDocument();
    expect(screen.getByText(/Missing heartbeats/)).toBeVisible();

    rerender(<LiveConfigStatus groupName="alerts.runtime" refreshKey={2} />);
    expect(
      await screen.findByText(/Revision 42 applied on 1 of 1 reporting processes/),
    ).toBeVisible();
    expect(screen.getByText('Applied')).toBeVisible();
    expect(screen.queryByText(/Missing heartbeats/)).not.toBeInTheDocument();
  });

  it('distinguishes an empty registry from missing heartbeats', async () => {
    vi.mocked(getLiveConfigStatus).mockResolvedValue(status([instance({ lifecycle: 'stopped' })]));
    render(<LiveConfigStatus groupName="alerts.runtime" />);
    expect(await screen.findByText('No processes are registered.')).toBeVisible();
    expect(screen.queryByText(/heartbeats|Revision 42 applied/)).not.toBeInTheDocument();
  });

  it('never counts a lost heartbeat as applied', () => {
    expect(describeInstance(instance({ stale: true }), 42, 'e1')).toEqual({
      label: 'Unknown — no heartbeat',
      tone: 'warn',
    });
    expect(describeInstance(instance({}, { reconciled_revision: 41 }), 42, 'e1').label).toBe(
      'Applying',
    );
    expect(describeInstance(instance({ supports: false }), 42, 'e1').label).toBe(
      'Unsupported build',
    );
    expect(describeInstance(instance({}, { epoch: 'old' }), 42, 'e1').label).toBe(
      'Not reported yet',
    );
    expect(describeInstance(instance({}, { state: 'failed' }), 42, 'e1').label).toMatch(
      /previous values in use/,
    );
    expect(describeInstance(instance({}, { state: 'dormant-frozen' }), 42, 'e1').label).toBe(
      'Frozen until restart',
    );
  });

  it('names an error code and cleanup trouble, never a value', async () => {
    vi.mocked(getLiveConfigStatus).mockResolvedValue(
      status([
        instance(
          {},
          {
            state: 'invalid',
            error_code: 'channels_conflict',
            error_keys: ['WECOM_ALERTS_WEBHOOK_URL'],
          },
        ),
        instance({ instance_id: 'x2' }, { cleanup_degraded: true, detail: { detector: 'paused' } }),
      ]),
    );
    render(<LiveConfigStatus groupName="alerts.runtime" />);
    expect(
      await screen.findByText(/error: channels_conflict; WECOM_ALERTS_WEBHOOK_URL/),
    ).toBeInTheDocument();
    expect(screen.getByText(/cleanup degraded; detector paused/)).toBeInTheDocument();
  });

  it('says when the group is not activated', async () => {
    vi.mocked(getLiveConfigStatus).mockResolvedValue(
      status([instance({}, { state: 'dormant', pending_keys: ['SLACK_WEBHOOK_URL'] })], false),
    );
    render(<LiveConfigStatus groupName="alerts.runtime" />);
    expect(
      await screen.findByText(/Not activated: saved changes apply after a restart/),
    ).toBeInTheDocument();
    expect(screen.getByText('Waiting for restart')).toBeInTheDocument();
    expect(screen.getByText(/differs from saved: SLACK_WEBHOOK_URL/)).toBeInTheDocument();
  });

  it('reports a status read failure', async () => {
    vi.mocked(getLiveConfigStatus).mockRejectedValue(new Error('offline'));
    render(<LiveConfigStatus groupName="alerts.runtime" />);
    expect(await screen.findByRole('alert')).toHaveTextContent('Could not read the status');
  });

  it('does not poll while the page is hidden, and reads again on coming back', async () => {
    vi.useFakeTimers();
    let visibility: DocumentVisibilityState = 'hidden';
    const spy = vi.spyOn(document, 'visibilityState', 'get').mockImplementation(() => visibility);
    onTestFinished(() => {
      spy.mockRestore();
      vi.useRealTimers();
    });
    vi.mocked(getLiveConfigStatus).mockResolvedValue(status([instance()]));
    render(<LiveConfigStatus groupName="alerts.runtime" />);
    await act(async () => vi.advanceTimersByTimeAsync(0));
    await act(async () => vi.advanceTimersByTimeAsync(120_000));
    expect(getLiveConfigStatus).toHaveBeenCalledTimes(1);

    visibility = 'visible';
    await act(async () => void document.dispatchEvent(new Event('visibilitychange')));
    expect(getLiveConfigStatus).toHaveBeenCalledTimes(2);
  });

  it('keeps the status read after a save when an earlier read answers last', async () => {
    let answerEarlier!: (value: Status) => void;
    const at = (revision: number) => ({
      ...status([instance()]),
      groups: [],
      version: { epoch: 'e1', revision },
    });
    vi.mocked(getLiveConfigStatus)
      .mockReturnValueOnce(new Promise((resolve) => (answerEarlier = resolve)))
      .mockResolvedValueOnce(at(43));
    const { rerender } = render(<LiveConfigStatus groupName="alerts.runtime" refreshKey={1} />);
    rerender(<LiveConfigStatus groupName="alerts.runtime" refreshKey={2} />);
    expect(await screen.findByText(/revision 43/)).toBeInTheDocument();

    await act(async () => answerEarlier(at(42)));
    expect(screen.getByText(/revision 43/)).toBeInTheDocument();
  });
});
