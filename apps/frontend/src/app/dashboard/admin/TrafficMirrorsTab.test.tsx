// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('@/lib/api/admin', () => ({
  deleteTrafficMirror: vi.fn(),
  getTrafficMirror: vi.fn(),
  getTrafficMirrorPair: vi.fn(),
  getTrafficMirrorSummary: vi.fn(),
  listModelVisibility: vi.fn(),
  listProviderRoutes: vi.fn(),
  listTrafficMirrorPairs: vi.fn(),
  listTrafficMirrors: vi.fn(),
  saveTrafficMirror: vi.fn(),
  stopTrafficMirror: vi.fn(),
  updateTrafficMirrorSettings: vi.fn(),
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

import toast from 'react-hot-toast';
import {
  deleteTrafficMirror,
  getTrafficMirrorSummary,
  listModelVisibility,
  listProviderRoutes,
  listTrafficMirrorPairs,
  listTrafficMirrors,
  saveTrafficMirror,
  stopTrafficMirror,
  updateTrafficMirrorSettings,
} from '@/lib/api/admin';
import { APIError } from '@/lib/utils/errors';
import {
  CANDIDATE_ROUTE,
  SOURCE_MODEL,
  mirrorList,
  mirrorRoute,
  mirrorSummary,
  mirrorTest,
} from '@/test-utils/trafficMirrors';

import { TrafficMirrorsTab, payloadFromTest } from './TrafficMirrorsTab';

const asked = () =>
  new APIError(
    'ADMIN_CONFIRMATION_REQUIRED',
    'Copying more requests needs your confirmation: your password, or the code or single sign-on your account confirms with.',
    403,
  );

const running = () =>
  mirrorTest({ state: 'running', active: true, inactive_reason: null, version: 4 });

async function renderTab() {
  render(<TrafficMirrorsTab />);
  return screen.findByRole('table', { name: 'Mirror tests' });
}

function settingsCard() {
  return screen.getByRole('group', { name: 'Mirroring settings' });
}

describe('TrafficMirrorsTab', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    twoFactor.enabled = false;
    vi.mocked(listTrafficMirrors).mockResolvedValue(mirrorList());
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: [],
      routes: [mirrorRoute(SOURCE_MODEL, CANDIDATE_ROUTE)],
    });
    vi.mocked(listModelVisibility).mockResolvedValue({ models: [] });
  });

  afterEach(() => {
    cleanup();
  });

  it('lists each test with what it does now, its warnings and its copies today', async () => {
    vi.mocked(listTrafficMirrors).mockResolvedValue(
      mirrorList({
        tests: [
          mirrorTest({
            state: 'running',
            active: true,
            inactive_reason: null,
            warnings: ['staging_target', 'brand_new_warning'],
          }),
          mirrorTest({
            test_id: 'other-model',
            name: 'Other model',
            target: { mode: 'route', model: 'qwen3', route_id: null },
            inactive_reason: 'target_unavailable',
            target_problem: 'qwen3 has no live route',
            applied_here: false,
            spend_today: null,
          }),
        ],
      }),
    );
    const table = await renderTab();
    const [first, second] = within(table).getAllByRole('row').slice(1);

    expect(within(first).getByText('GLM candidate engine')).toBeInTheDocument();
    expect(within(first).getByText('5%')).toBeInTheDocument();
    expect(within(first).getByText(CANDIDATE_ROUTE)).toBeInTheDocument();
    expect(within(first).getByText('Copying')).toBeInTheDocument();
    expect(within(first).getByText('Staging')).toHaveAttribute(
      'title',
      expect.stringContaining('staging gateway'),
    );
    // A warning this release does not know is shown as sent.
    expect(within(first).getByText('brand_new_warning')).toBeInTheDocument();
    expect(within(first).getByText('120')).toBeInTheDocument();
    expect(within(first).getByText('$0.4200')).toBeInTheDocument();
    expect(within(first).getByRole('button', { name: 'Stop' })).toBeInTheDocument();

    expect(within(second).getByText('qwen3 (weighted pick)')).toBeInTheDocument();
    expect(within(second).getByText('Target unavailable')).toBeInTheDocument();
    expect(within(second).getByText('qwen3 has no live route')).toBeInTheDocument();
    expect(within(second).getByText('Not yet applied here')).toBeInTheDocument();
    expect(within(second).getByRole('button', { name: 'Start' })).toBeInTheDocument();

    expect(within(settingsCard()).getByText('Off')).toBeInTheDocument();
  });

  it('turns mirroring on once the administrator confirms, sending the password the second time', async () => {
    vi.mocked(updateTrafficMirrorSettings)
      .mockRejectedValueOnce(asked())
      .mockResolvedValueOnce({ enabled: true, max_in_flight: 8, retention_days: 30 });
    await renderTab();

    fireEvent.click(within(settingsCard()).getByRole('button', { name: 'Turn on' }));
    const dialog = await screen.findByRole('dialog', { name: 'Turn traffic mirroring on?' });
    fireEvent.change(within(dialog).getByLabelText('Your password'), {
      target: { value: 'admin-password' },
    });
    // The list read after the save reports the switch as the gateway now has it.
    vi.mocked(listTrafficMirrors).mockResolvedValue(
      mirrorList({ settings: { enabled: true, max_in_flight: 8, retention_days: 30 } }),
    );
    fireEvent.click(within(dialog).getByRole('button', { name: 'Turn on' }));

    await waitFor(() => expect(updateTrafficMirrorSettings).toHaveBeenCalledTimes(2));
    expect(vi.mocked(updateTrafficMirrorSettings).mock.calls).toEqual([
      [{ enabled: true }, undefined],
      [{ enabled: true }, 'admin-password'],
    ]);
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(within(settingsCard()).getByText('On')).toBeInTheDocument();
  });

  it('sends an empty password when an authenticator confirms instead', async () => {
    twoFactor.enabled = true;
    vi.mocked(updateTrafficMirrorSettings)
      .mockRejectedValueOnce(asked())
      .mockResolvedValueOnce({ enabled: true, max_in_flight: 8, retention_days: 30 });
    await renderTab();

    fireEvent.click(within(settingsCard()).getByRole('button', { name: 'Turn on' }));
    const dialog = await screen.findByRole('dialog', { name: 'Turn traffic mirroring on?' });
    expect(within(dialog).queryByLabelText('Your password')).not.toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Turn on' }));

    await waitFor(() => expect(updateTrafficMirrorSettings).toHaveBeenCalledTimes(2));
    expect(vi.mocked(updateTrafficMirrorSettings).mock.calls[1]).toEqual([{ enabled: true }, '']);
  });

  it('turns mirroring off at once, never asking', async () => {
    vi.mocked(listTrafficMirrors).mockResolvedValue(
      mirrorList({ settings: { enabled: true, max_in_flight: 8, retention_days: 30 } }),
    );
    vi.mocked(updateTrafficMirrorSettings).mockResolvedValue({
      enabled: false,
      max_in_flight: 8,
      retention_days: 30,
    });
    await renderTab();

    fireEvent.click(within(settingsCard()).getByRole('button', { name: 'Turn off' }));

    await waitFor(() =>
      expect(updateTrafficMirrorSettings).toHaveBeenCalledWith({ enabled: false }, undefined),
    );
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('saves only the limits that changed', async () => {
    vi.mocked(updateTrafficMirrorSettings).mockResolvedValue({
      enabled: false,
      max_in_flight: 4,
      retention_days: 30,
    });
    await renderTab();
    const card = settingsCard();
    const save = within(card).getByRole('button', { name: 'Save limits' });
    expect(save).toBeDisabled();

    fireEvent.change(within(card).getByLabelText('Copies at once, per process'), {
      target: { value: '400' },
    });
    expect(save).toBeDisabled();
    fireEvent.change(within(card).getByLabelText('Copies at once, per process'), {
      target: { value: '4' },
    });
    fireEvent.click(save);

    await waitFor(() =>
      expect(updateTrafficMirrorSettings).toHaveBeenCalledWith({ max_in_flight: 4 }, undefined),
    );
  });

  it('starts a stored test as it is, once the administrator confirms', async () => {
    // The tab lists this very object: the fixture's expiry is read from the
    // clock, so a test built a moment later would differ from the one shown.
    const test = mirrorTest();
    vi.mocked(listTrafficMirrors).mockResolvedValue(mirrorList({ tests: [test] }));
    vi.mocked(saveTrafficMirror)
      .mockRejectedValueOnce(asked())
      .mockResolvedValueOnce({ ...test, state: 'running', version: 4 });
    await renderTab();

    fireEvent.click(screen.getByRole('button', { name: 'Start' }));
    const dialog = await screen.findByRole('dialog', { name: 'Start mirror test glm-candidate?' });
    expect(within(dialog).getByText(/It copies 5% of the requests to/)).toBeInTheDocument();
    fireEvent.change(within(dialog).getByLabelText('Your password'), {
      target: { value: 'admin-password' },
    });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Start test' }));

    await waitFor(() => expect(saveTrafficMirror).toHaveBeenCalledTimes(2));
    const expected = payloadFromTest(test, { state: 'running' });
    expect(vi.mocked(saveTrafficMirror).mock.calls).toEqual([
      ['glm-candidate', expected, undefined],
      ['glm-candidate', expected, 'admin-password'],
    ]);
    // The stored salt and expiry are kept, and the edit names the version it read.
    expect(expected).toMatchObject({
      expected_version: 3,
      salt: null,
      expires_at: test.expires_at,
    });
    expect(toast.success).toHaveBeenCalledWith('Started glm-candidate');
  });

  it("shows the gateway's reason when it refuses to start a test", async () => {
    vi.mocked(saveTrafficMirror).mockRejectedValueOnce(
      new APIError(
        'UNKNOWN_ERROR',
        `Route ${CANDIDATE_ROUTE} is disabled by an administrator`,
        422,
      ),
    );
    await renderTab();

    fireEvent.click(screen.getByRole('button', { name: 'Start' }));

    expect(
      await screen.findByText(
        `glm-candidate: Route ${CANDIDATE_ROUTE} is disabled by an administrator`,
      ),
    ).toBeInTheDocument();
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('keeps a 409 in the words the gateway gave', async () => {
    vi.mocked(saveTrafficMirror).mockRejectedValueOnce(
      new APIError(
        'USER_ALREADY_EXISTS',
        'glm-candidate changed since it was loaded; reload it',
        409,
      ),
    );
    await renderTab();

    fireEvent.click(screen.getByRole('button', { name: 'Start' }));

    expect(
      await screen.findByText(
        'glm-candidate: glm-candidate changed since it was loaded; reload it',
      ),
    ).toBeInTheDocument();
  });

  it('opens an expired test in the editor, to set a new expiry before it runs', async () => {
    vi.mocked(listTrafficMirrors).mockResolvedValue(
      mirrorList({
        tests: [
          mirrorTest({
            expires_at: '2026-01-01T00:00:00Z',
            inactive_reason: 'expired',
          }),
        ],
      }),
    );
    await renderTab();

    fireEvent.click(screen.getByRole('button', { name: 'Start' }));

    const editor = await screen.findByRole('dialog', { name: 'Edit mirror test glm-candidate' });
    expect(within(editor).getByLabelText(/Run the test/)).toBeChecked();
    expect(within(editor).getByRole('button', { name: 'Save and run' })).toBeInTheDocument();
    expect(saveTrafficMirror).not.toHaveBeenCalled();
  });

  it('stops a test at once, never asking', async () => {
    vi.mocked(listTrafficMirrors).mockResolvedValue(mirrorList({ tests: [running()] }));
    let stopped: (test: Awaited<ReturnType<typeof stopTrafficMirror>>) => void = () => undefined;
    vi.mocked(stopTrafficMirror).mockImplementation(
      () =>
        new Promise((resolve) => {
          stopped = resolve;
        }),
    );
    await renderTab();

    fireEvent.click(screen.getByRole('button', { name: 'Stop' }));

    expect(await screen.findByRole('button', { name: 'Stopping…' })).toBeDisabled();
    expect(stopTrafficMirror).toHaveBeenCalledWith('glm-candidate');
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    stopped(mirrorTest({ version: 5 }));
    await waitFor(() =>
      expect(screen.queryByRole('button', { name: 'Stopping…' })).not.toBeInTheDocument(),
    );
  });

  it("never labels a save in flight as the row's stop", async () => {
    vi.mocked(listTrafficMirrors).mockResolvedValue(mirrorList({ tests: [running()] }));
    vi.mocked(saveTrafficMirror).mockImplementation(() => new Promise(() => undefined));
    const table = await renderTab();

    fireEvent.click(within(table).getByRole('button', { name: 'Edit' }));
    const editor = await screen.findByRole('dialog', { name: 'Edit mirror test glm-candidate' });
    fireEvent.click(within(editor).getByRole('button', { name: 'Save and run' }));

    await waitFor(() => expect(saveTrafficMirror).toHaveBeenCalled());
    expect(within(table).getByRole('button', { name: 'Stop' })).toBeDisabled();
    expect(within(table).queryByRole('button', { name: 'Stopping…' })).not.toBeInTheDocument();
  });

  it('deletes a test once its id is typed', async () => {
    vi.mocked(deleteTrafficMirror).mockResolvedValue({
      test_id: 'glm-candidate',
      deleted: true,
      results_deleted: true,
    });
    await renderTab();

    fireEvent.click(screen.getByRole('button', { name: 'Delete' }));
    const dialog = await screen.findByRole('dialog', { name: 'Delete mirror test glm-candidate?' });
    expect(within(dialog).getByText(/its results are deleted with it/)).toBeInTheDocument();
    const confirm = within(dialog).getByRole('button', { name: 'Delete test' });
    expect(confirm).toBeDisabled();
    fireEvent.change(within(dialog).getByLabelText('Type glm-candidate to confirm'), {
      target: { value: 'glm-candidate' },
    });
    fireEvent.click(confirm);

    await waitFor(() => expect(deleteTrafficMirror).toHaveBeenCalledWith('glm-candidate'));
    expect(toast.success).toHaveBeenCalledWith('Deleted glm-candidate');
  });

  it('names the stored tests it cannot read, and offers to delete each', async () => {
    vi.mocked(listTrafficMirrors).mockResolvedValue(
      mirrorList({
        unreadable: [
          {
            test_id: 'broken-a',
            reason: 'unknown key: colour',
            updated_at: null,
            updated_by: null,
          },
          {
            test_id: 'broken-b',
            reason: 'unsupported version 9',
            updated_at: null,
            updated_by: null,
          },
        ],
      }),
    );
    await renderTab();

    expect(
      screen.getByText(
        '2 stored tests cannot be read, so they never run. Delete them, or restore them from a backup.',
      ),
    ).toBeInTheDocument();
    expect(screen.getByText('unknown key: colour')).toBeInTheDocument();
    expect(screen.getAllByRole('button', { name: 'Delete' })).toHaveLength(3);
  });

  it('allows no new test once the deployment holds as many as it may', async () => {
    vi.mocked(listTrafficMirrors).mockResolvedValue(
      mirrorList({ limits: { ...mirrorList().limits, max_tests: 1 } }),
    );
    await renderTab();

    expect(screen.getByRole('button', { name: 'New test' })).toBeDisabled();
  });

  it('says why the tests could not be loaded, and retries', async () => {
    vi.mocked(listTrafficMirrors)
      .mockRejectedValueOnce(new APIError('UNKNOWN_ERROR', 'Traffic mirroring is unavailable', 503))
      .mockResolvedValueOnce(mirrorList());
    render(<TrafficMirrorsTab />);

    expect(
      await screen.findByText('Could not load the mirror tests: Traffic mirroring is unavailable'),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));

    expect(await screen.findByRole('table', { name: 'Mirror tests' })).toBeInTheDocument();
  });

  it("shows a test's results over the window chosen", async () => {
    vi.mocked(getTrafficMirrorSummary).mockResolvedValue(mirrorSummary());
    vi.mocked(listTrafficMirrorPairs).mockResolvedValue({
      test_id: 'glm-candidate',
      samples: [],
      next_cursor: null,
    });
    await renderTab();

    fireEvent.click(screen.getByRole('button', { name: 'Results' }));

    expect(await screen.findByRole('region', { name: 'Comparison' })).toBeInTheDocument();
    expect(getTrafficMirrorSummary).toHaveBeenCalledWith('glm-candidate', {
      hours: 24,
      refresh: false,
    });
    vi.mocked(getTrafficMirrorSummary).mockResolvedValue(mirrorSummary({ hours: 168 }));
    fireEvent.click(
      within(screen.getByRole('group', { name: 'Results window' })).getByRole('button', {
        name: '7d',
      }),
    );

    await waitFor(() =>
      expect(getTrafficMirrorSummary).toHaveBeenLastCalledWith('glm-candidate', {
        hours: 168,
        refresh: false,
      }),
    );
    await waitFor(() =>
      expect(listTrafficMirrorPairs).toHaveBeenLastCalledWith(
        'glm-candidate',
        expect.objectContaining({ hours: 168, outcome: 'all' }),
      ),
    );
    fireEvent.click(screen.getByRole('button', { name: 'Hide results' }));
    expect(screen.queryByRole('region', { name: 'Comparison' })).not.toBeInTheDocument();
  });
});
