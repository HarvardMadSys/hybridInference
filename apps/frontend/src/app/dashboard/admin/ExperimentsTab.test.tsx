// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('@/lib/api/admin', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api/admin')>()),
  deleteExperiment: vi.fn(),
  getExperiment: vi.fn(),
  listExperiments: vi.fn(),
  listModelVisibility: vi.fn(),
  listProviderRoutes: vi.fn(),
  saveExperiment: vi.fn(),
  stopExperiment: vi.fn(),
  updateExperimentSettings: vi.fn(),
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
  deleteExperiment,
  listExperiments,
  listModelVisibility,
  listProviderRoutes,
  saveExperiment,
  stopExperiment,
  updateExperimentSettings,
} from '@/lib/api/admin';
import { APIError } from '@/lib/utils/errors';
import {
  CANDIDATE_ROUTE,
  EXPERIMENT_LIMITS,
  SOURCE_MODEL,
  makeExperiment,
  makeExperimentList,
  makeRoute,
} from '@/test-utils/experiments';

import { ExperimentsTab, breachesOf, payloadFromExperiment } from './ExperimentsTab';

const asked = () =>
  new APIError(
    'ADMIN_CONFIRMATION_REQUIRED',
    'Running more requests in shadow needs your confirmation: your password, or the code or single sign-on your account confirms with.',
    403,
  );

const running = () =>
  makeExperiment({ state: 'running', active: true, inactive_reason: null, version: 4 });

async function renderTab() {
  render(<ExperimentsTab />);
  return screen.findByRole('table', { name: 'Experiments' });
}

function settingsCard() {
  return screen.getByRole('group', { name: 'Experiment settings' });
}

function rows(table: HTMLElement) {
  return within(table).getAllByRole('row').slice(1);
}

describe('ExperimentsTab', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    twoFactor.enabled = false;
    vi.mocked(listExperiments).mockResolvedValue(makeExperimentList());
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: [],
      routes: [makeRoute(SOURCE_MODEL, CANDIDATE_ROUTE)],
    });
    vi.mocked(listModelVisibility).mockResolvedValue({ models: [], applications: [] });
  });

  afterEach(() => {
    cleanup();
  });

  it('lists each experiment with its variant, the APIs it copies, what it does now and its shadows today', async () => {
    vi.mocked(listExperiments).mockResolvedValue(
      makeExperimentList({
        experiments: [
          makeExperiment({
            state: 'running',
            active: true,
            inactive_reason: null,
            warnings: ['staging_target', 'brand_new_warning'],
          }),
          makeExperiment({
            experiment_id: 'other-model',
            name: 'Other model',
            variant: { kind: 'engine', target: { mode: 'route', model: 'qwen3', route_id: null } },
            filters: { ...makeExperiment().filters, surfaces: ['responses', 'chat'] },
            inactive_reason: 'variant_unavailable',
            variant_problem: 'qwen3 has no live route',
            applied_here: false,
            spend_today: null,
          }),
        ],
      }),
    );
    const table = await renderTab();
    const [first, second] = rows(table);

    expect(within(first).getByText('GLM candidate engine')).toBeInTheDocument();
    expect(within(first).getByText('v3')).toBeInTheDocument();
    expect(within(first).getByText('5%')).toBeInTheDocument();
    expect(within(first).getByText('Every API')).toBeInTheDocument();
    expect(within(first).getByText('Engine')).toBeInTheDocument();
    expect(within(first).getByText(CANDIDATE_ROUTE)).toBeInTheDocument();
    expect(within(first).getByText('Running')).toBeInTheDocument();
    expect(within(first).getByText('Staging')).toHaveAttribute(
      'title',
      expect.stringContaining('staging gateway'),
    );
    // A warning this release does not know is shown as sent.
    expect(within(first).getByText('brand_new_warning')).toBeInTheDocument();
    expect(within(first).getByText('120')).toBeInTheDocument();
    expect(within(first).getByText('$0.4200')).toBeInTheDocument();
    expect(within(first).getByRole('button', { name: 'Stop' })).toBeInTheDocument();

    // The APIs are named in the console's order, whatever order they were saved in.
    expect(within(second).getByText('Chat completions, Responses')).toBeInTheDocument();
    expect(within(second).getByText('qwen3 (weighted pick)')).toBeInTheDocument();
    expect(within(second).getByText('Variant unavailable')).toBeInTheDocument();
    expect(within(second).getByText('qwen3 has no live route')).toBeInTheDocument();
    expect(within(second).getByText('Not yet applied here')).toBeInTheDocument();
    expect(within(second).getByRole('button', { name: 'Start' })).toBeInTheDocument();

    expect(within(settingsCard()).getByText('Off')).toBeInTheDocument();
    expect(screen.queryByText('Isolation breach')).not.toBeInTheDocument();
  });

  it('marks the experiments the research platform proposed', async () => {
    vi.mocked(listExperiments).mockResolvedValue(
      makeExperimentList({
        experiments: [
          makeExperiment(),
          makeExperiment({ experiment_id: 'oe-latency-study', name: 'Latency study' }),
        ],
      }),
    );
    const table = await renderTab();
    const [own, research] = rows(table);

    expect(within(own).queryByText('Research (openEval)')).not.toBeInTheDocument();
    expect(within(research).getByText('Research (openEval)')).toHaveAttribute(
      'title',
      expect.stringContaining('consented to research use'),
    );
  });

  it('shows what a prompt experiment adds to its shadows, the whole text on hover', async () => {
    const long = `Answer in plain words. ${'Keep it short. '.repeat(10)}`;
    vi.mocked(listExperiments).mockResolvedValue(
      makeExperimentList({
        experiments: [
          makeExperiment({
            variant: {
              kind: 'prompt',
              target: { mode: 'route', model: SOURCE_MODEL, route_id: CANDIDATE_ROUTE },
              system: { at: 'start', text: long },
              user: { at: 'end', text: 'Be concise.' },
            },
          }),
        ],
      }),
    );
    const [row] = rows(await renderTab());

    expect(within(row).getByText('Prompt')).toBeInTheDocument();
    expect(within(row).getByText(CANDIDATE_ROUTE)).toBeInTheDocument();
    expect(within(row).getByText(/^User message, at the end:/)).toHaveTextContent(
      'User message, at the end: Be concise.',
    );
    const system = within(row).getByText(/^System prompt, at the start:/);
    expect(system).toHaveAttribute('title', long);
    expect(system.textContent).toContain('…');
  });

  it('shows the text a research prompt experiment adds before it is started', async () => {
    const experiment = makeExperiment({
      experiment_id: 'oe-concise',
      variant: {
        kind: 'prompt',
        target: { mode: 'route', model: 'lab', route_id: 'lab:one' },
        system: null,
        user: { at: 'end', text: 'Be concise.\nUse lists.' },
      },
    });
    vi.mocked(listExperiments).mockResolvedValue(makeExperimentList({ experiments: [experiment] }));
    vi.mocked(saveExperiment).mockRejectedValueOnce(asked());
    await renderTab();

    fireEvent.click(screen.getByRole('button', { name: 'Start' }));
    const dialog = await screen.findByRole('dialog', { name: 'Start experiment oe-concise?' });

    expect(dialog).toHaveTextContent("Each shadow's prompt is changed first");
    expect(within(dialog).getByText(/Be concise\./)).toHaveTextContent('Be concise. Use lists.');
    expect(dialog).toHaveTextContent('The researcher wrote this text. Read it before starting');
  });

  it('links each experiment to its results in the Results section', async () => {
    const table = await renderTab();

    expect(within(rows(table)[0]).getByRole('link', { name: 'Results' })).toHaveAttribute(
      'href',
      '/dashboard/admin/experiments/results?experiment=glm-candidate',
    );
  });

  it('names the writes the isolation guards stopped, on the row and above the table', async () => {
    vi.mocked(listExperiments).mockResolvedValue(
      makeExperimentList({
        experiments: [
          makeExperiment({ isolation_breaches: { spend: 1, api_log: 2, response_save: 0 } }),
        ],
      }),
    );
    const table = await renderTab();

    expect(within(rows(table)[0]).getByText('Isolation breach')).toHaveAttribute(
      'title',
      expect.stringContaining('2 × request log row, 1 × spend'),
    );
    const alert = screen
      .getByText(/stopped writes that shadows must never make/)
      .closest('[role="alert"]');
    expect(alert).toHaveTextContent('glm-candidate: 2 × request log row, 1 × spend');
    expect(alert).toHaveTextContent('experiment_isolation_breach');
  });

  it('turns experiments on once the administrator confirms, sending the password the second time', async () => {
    vi.mocked(updateExperimentSettings)
      .mockRejectedValueOnce(asked())
      .mockResolvedValueOnce({ enabled: true, max_in_flight: 8, retention_days: 30 });
    await renderTab();

    fireEvent.click(within(settingsCard()).getByRole('button', { name: 'Turn on' }));
    const dialog = await screen.findByRole('dialog', { name: 'Turn experiments on?' });
    fireEvent.change(within(dialog).getByLabelText('Your password'), {
      target: { value: 'admin-password' },
    });
    // The list read after the save reports the switch as the gateway now has it.
    vi.mocked(listExperiments).mockResolvedValue(
      makeExperimentList({ settings: { enabled: true, max_in_flight: 8, retention_days: 30 } }),
    );
    fireEvent.click(within(dialog).getByRole('button', { name: 'Turn on' }));

    await waitFor(() => expect(updateExperimentSettings).toHaveBeenCalledTimes(2));
    expect(vi.mocked(updateExperimentSettings).mock.calls).toEqual([
      [{ enabled: true }, undefined],
      [{ enabled: true }, 'admin-password'],
    ]);
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(within(settingsCard()).getByText('On')).toBeInTheDocument();
  });

  it('sends an empty password when an authenticator confirms instead', async () => {
    twoFactor.enabled = true;
    vi.mocked(updateExperimentSettings)
      .mockRejectedValueOnce(asked())
      .mockResolvedValueOnce({ enabled: true, max_in_flight: 8, retention_days: 30 });
    await renderTab();

    fireEvent.click(within(settingsCard()).getByRole('button', { name: 'Turn on' }));
    const dialog = await screen.findByRole('dialog', { name: 'Turn experiments on?' });
    expect(within(dialog).queryByLabelText('Your password')).not.toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Turn on' }));

    await waitFor(() => expect(updateExperimentSettings).toHaveBeenCalledTimes(2));
    expect(vi.mocked(updateExperimentSettings).mock.calls[1]).toEqual([{ enabled: true }, '']);
  });

  it('turns experiments off at once, never asking', async () => {
    vi.mocked(listExperiments).mockResolvedValue(
      makeExperimentList({ settings: { enabled: true, max_in_flight: 8, retention_days: 30 } }),
    );
    vi.mocked(updateExperimentSettings).mockResolvedValue({
      enabled: false,
      max_in_flight: 8,
      retention_days: 30,
    });
    await renderTab();

    fireEvent.click(within(settingsCard()).getByRole('button', { name: 'Turn off' }));

    await waitFor(() =>
      expect(updateExperimentSettings).toHaveBeenCalledWith({ enabled: false }, undefined),
    );
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('saves only the limits that changed', async () => {
    vi.mocked(updateExperimentSettings).mockResolvedValue({
      enabled: false,
      max_in_flight: 4,
      retention_days: 30,
    });
    await renderTab();
    const card = settingsCard();
    const save = within(card).getByRole('button', { name: 'Save limits' });
    expect(save).toBeDisabled();

    fireEvent.change(within(card).getByLabelText('Shadows at once, per process'), {
      target: { value: '400' },
    });
    expect(save).toBeDisabled();
    fireEvent.change(within(card).getByLabelText('Shadows at once, per process'), {
      target: { value: '4' },
    });
    fireEvent.click(save);

    await waitFor(() =>
      expect(updateExperimentSettings).toHaveBeenCalledWith({ max_in_flight: 4 }, undefined),
    );
  });

  it('starts a stored experiment as it is, once the administrator confirms', async () => {
    // The tab lists this very object: the fixture's expiry is read from the
    // clock, so an experiment built a moment later would differ from the one shown.
    const experiment = makeExperiment();
    vi.mocked(listExperiments).mockResolvedValue(makeExperimentList({ experiments: [experiment] }));
    vi.mocked(saveExperiment)
      .mockRejectedValueOnce(asked())
      .mockResolvedValueOnce({ ...experiment, state: 'running', version: 4 });
    await renderTab();

    fireEvent.click(screen.getByRole('button', { name: 'Start' }));
    const dialog = await screen.findByRole('dialog', { name: 'Start experiment glm-candidate?' });
    expect(dialog).toHaveTextContent(
      `It runs 5% of the requests to ${SOURCE_MODEL} again in shadow, sent to ${CANDIDATE_ROUTE}`,
    );
    fireEvent.change(within(dialog).getByLabelText('Your password'), {
      target: { value: 'admin-password' },
    });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Start experiment' }));

    await waitFor(() => expect(saveExperiment).toHaveBeenCalledTimes(2));
    const expected = payloadFromExperiment(experiment, { state: 'running' });
    expect(vi.mocked(saveExperiment).mock.calls).toEqual([
      ['glm-candidate', expected, undefined],
      ['glm-candidate', expected, 'admin-password'],
    ]);
    // The stored variant, APIs, salt and expiry are kept, and the edit names
    // the version it read.
    expect(expected).toMatchObject({
      expected_version: 3,
      salt: null,
      expires_at: experiment.expires_at,
      variant: experiment.variant,
      filters: { surfaces: ['chat', 'completions', 'messages', 'responses'] },
    });
    expect(toast.success).toHaveBeenCalledWith('Started glm-candidate');
  });

  it("shows the gateway's reason when it refuses to start an experiment", async () => {
    vi.mocked(saveExperiment).mockRejectedValueOnce(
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
    vi.mocked(saveExperiment).mockRejectedValueOnce(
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

  it('opens an expired experiment in the editor, to set a new expiry before it runs', async () => {
    vi.mocked(listExperiments).mockResolvedValue(
      makeExperimentList({
        experiments: [
          makeExperiment({
            expires_at: '2026-01-01T00:00:00Z',
            inactive_reason: 'expired',
          }),
        ],
      }),
    );
    await renderTab();

    fireEvent.click(screen.getByRole('button', { name: 'Start' }));

    const editor = await screen.findByRole('dialog', { name: 'Edit experiment glm-candidate' });
    expect(within(editor).getByLabelText(/Run the experiment/)).toBeChecked();
    expect(within(editor).getByRole('button', { name: 'Save and run' })).toBeInTheDocument();
    expect(saveExperiment).not.toHaveBeenCalled();
  });

  it('stops an experiment at once, never asking', async () => {
    vi.mocked(listExperiments).mockResolvedValue(makeExperimentList({ experiments: [running()] }));
    let stopped: (experiment: Awaited<ReturnType<typeof stopExperiment>>) => void = () => undefined;
    vi.mocked(stopExperiment).mockImplementation(
      () =>
        new Promise((resolve) => {
          stopped = resolve;
        }),
    );
    await renderTab();

    fireEvent.click(screen.getByRole('button', { name: 'Stop' }));

    expect(await screen.findByRole('button', { name: 'Stopping…' })).toBeDisabled();
    expect(stopExperiment).toHaveBeenCalledWith('glm-candidate');
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    stopped(makeExperiment({ version: 5 }));
    await waitFor(() =>
      expect(screen.queryByRole('button', { name: 'Stopping…' })).not.toBeInTheDocument(),
    );
  });

  it("never labels a save in flight as the row's stop", async () => {
    vi.mocked(listExperiments).mockResolvedValue(makeExperimentList({ experiments: [running()] }));
    vi.mocked(saveExperiment).mockImplementation(() => new Promise(() => undefined));
    const table = await renderTab();

    fireEvent.click(within(table).getByRole('button', { name: 'Edit' }));
    const editor = await screen.findByRole('dialog', { name: 'Edit experiment glm-candidate' });
    fireEvent.click(within(editor).getByRole('button', { name: 'Save and run' }));

    await waitFor(() => expect(saveExperiment).toHaveBeenCalled());
    expect(within(table).getByRole('button', { name: 'Stop' })).toBeDisabled();
    expect(within(table).queryByRole('button', { name: 'Stopping…' })).not.toBeInTheDocument();
  });

  it('deletes an experiment once its id is typed', async () => {
    vi.mocked(deleteExperiment).mockResolvedValue({
      experiment_id: 'glm-candidate',
      deleted: true,
      results_deleted: true,
    });
    await renderTab();

    fireEvent.click(screen.getByRole('button', { name: 'Delete' }));
    const dialog = await screen.findByRole('dialog', { name: 'Delete experiment glm-candidate?' });
    expect(within(dialog).getByText(/its results are deleted with it/)).toBeInTheDocument();
    const confirm = within(dialog).getByRole('button', { name: 'Delete experiment' });
    expect(confirm).toBeDisabled();
    fireEvent.change(within(dialog).getByLabelText('Type glm-candidate to confirm'), {
      target: { value: 'glm-candidate' },
    });
    fireEvent.click(confirm);

    await waitFor(() => expect(deleteExperiment).toHaveBeenCalledWith('glm-candidate'));
    expect(toast.success).toHaveBeenCalledWith('Deleted glm-candidate');
  });

  it('names the stored experiments it cannot read, and offers to delete each', async () => {
    vi.mocked(listExperiments).mockResolvedValue(
      makeExperimentList({
        unreadable: [
          {
            experiment_id: 'broken-a',
            reason: 'unknown key: colour',
            updated_at: null,
            updated_by: null,
          },
          {
            experiment_id: 'broken-b',
            reason: 'unknown variant kind: prompt',
            updated_at: null,
            updated_by: null,
          },
        ],
      }),
    );
    await renderTab();

    expect(
      screen.getByText(
        '2 stored experiments cannot be read, so they never run. Delete them, or restore them from a backup.',
      ),
    ).toBeInTheDocument();
    expect(screen.getByText('unknown key: colour')).toBeInTheDocument();
    expect(screen.getByText('unknown variant kind: prompt')).toBeInTheDocument();
    expect(screen.getAllByRole('button', { name: 'Delete' })).toHaveLength(3);
  });

  it('allows no new experiment once the deployment holds as many as it may', async () => {
    vi.mocked(listExperiments).mockResolvedValue(
      makeExperimentList({ limits: { ...EXPERIMENT_LIMITS, max_experiments: 1 } }),
    );
    await renderTab();

    expect(screen.getByRole('button', { name: 'New experiment' })).toBeDisabled();
  });

  it('says why the experiments could not be loaded, and retries', async () => {
    vi.mocked(listExperiments)
      .mockRejectedValueOnce(new APIError('UNKNOWN_ERROR', 'Experiments are unavailable', 503))
      .mockResolvedValueOnce(makeExperimentList());
    render(<ExperimentsTab />);

    expect(
      await screen.findByText('Could not load the experiments: Experiments are unavailable'),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));

    expect(await screen.findByRole('table', { name: 'Experiments' })).toBeInTheDocument();
  });
});

describe('payloadFromExperiment', () => {
  it('writes the experiment back as stored, with a copy of its variant and filters', () => {
    const experiment = makeExperiment();
    const payload = payloadFromExperiment(experiment, { rate: 0.1 });

    expect(payload).toMatchObject({
      expected_version: 3,
      salt: null,
      rate: 0.1,
      variant: experiment.variant,
      filters: experiment.filters,
    });
    expect(payload.variant).not.toBe(experiment.variant);
    expect(payload.variant.target).not.toBe(experiment.variant.target);
    expect(payload.filters).not.toBe(experiment.filters);
  });
});

describe('breachesOf', () => {
  it('lists the kinds that were stopped, the most frequent first', () => {
    expect(
      breachesOf({ isolation_breaches: { spend: 1, api_log: 2, rejection: 0, shared_spend: 1 } }),
    ).toEqual([
      ['api_log', 2],
      ['shared_spend', 1],
      ['spend', 1],
    ]);
    expect(breachesOf({ isolation_breaches: {} })).toEqual([]);
  });
});
