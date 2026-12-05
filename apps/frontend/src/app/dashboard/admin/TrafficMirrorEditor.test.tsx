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

vi.mock('@/components/providers/TwoFactorProvider', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/components/providers/TwoFactorProvider')>()),
  useTwoFactor: () => ({ status: { enabled: false }, isPending: false, refresh: vi.fn() }),
}));

import toast from 'react-hot-toast';
import {
  getTrafficMirror,
  listModelVisibility,
  listProviderRoutes,
  listTrafficMirrors,
  saveTrafficMirror,
  type SaveTrafficMirrorPayload,
} from '@/lib/api/admin';
import { APIError } from '@/lib/utils/errors';
import { chooseOption, openOptions, optionLabels } from '@/test-utils/select';
import {
  CANDIDATE_ROUTE,
  MIRROR_LIMITS,
  SOURCE_MODEL,
  mirrorList,
  mirrorRoute,
  mirrorTest,
} from '@/test-utils/trafficMirrors';

import {
  buildPayload,
  draftFrom,
  routeOptionLabel,
  toLocalInput,
  type TrafficMirrorDraft,
} from './TrafficMirrorEditor';
import { TrafficMirrorsTab } from './TrafficMirrorsTab';

const DAY_MS = 86_400_000;
const NOW = Date.parse('2026-12-05T12:00:00Z');

const ROUTES = [
  mirrorRoute(SOURCE_MODEL, 'glm-4.7:zai-api', { provider: 'zai', effective_weight: 1 }),
  mirrorRoute(SOURCE_MODEL, CANDIDATE_ROUTE),
  mirrorRoute(SOURCE_MODEL, 'glm-4.7:staging-api', { provider: 'staging' }),
  mirrorRoute(SOURCE_MODEL, 'glm-4.7:old-api', { disabled: true }),
  mirrorRoute('qwen3-admin', 'qwen3-admin:a-api', { effective_weight: 1 }),
];

function newDraft(changes: Partial<TrafficMirrorDraft> = {}): TrafficMirrorDraft {
  return {
    ...draftFrom(null, MIRROR_LIMITS, false),
    testId: 'new-test',
    name: 'New test',
    sourceModel: SOURCE_MODEL,
    targetModel: SOURCE_MODEL,
    targetRouteId: CANDIDATE_ROUTE,
    expiresAt: toLocalInput(new Date(NOW + 3 * DAY_MS)),
    ...changes,
  };
}

function build(
  draft: TrafficMirrorDraft,
  options: Partial<Parameters<typeof buildPayload>[1]> = {},
) {
  return buildPayload(draft, {
    creating: true,
    expectedVersion: null,
    limits: MIRROR_LIMITS,
    existingIds: ['glm-candidate'],
    now: NOW,
    ...options,
  });
}

describe('buildPayload', () => {
  it('turns a new test into the save the gateway takes', () => {
    const { payload, problems } = build(
      newDraft({
        ratePercent: '2.5',
        excludeUsers: 'user-1\nuser-2, user-1',
        dailyBudgetUsd: '',
        dailyRequests: '5000',
        maxPromptChars: '20000',
      }),
    );

    expect(problems).toEqual({});
    expect(payload).toMatchObject({
      expected_version: null,
      name: 'New test',
      source_model: SOURCE_MODEL,
      target: { mode: 'route', model: SOURCE_MODEL, route_id: CANDIDATE_ROUTE },
      rate: 0.025,
      salt: null,
      state: 'stopped',
      caps: { max_in_flight: 4, daily_budget_usd: null, daily_requests: 5000, timeout_s: 300 },
    });
    expect(payload.filters.exclude_users).toEqual(['user-1', 'user-2']);
    expect(payload.filters.max_prompt_chars).toBe(20000);
    expect(Date.parse(payload.expires_at ?? '')).toBe(
      new Date(toLocalInput(new Date(NOW + 3 * DAY_MS))).getTime(),
    );
  });

  it('refuses an id the gateway would refuse, or one already taken', () => {
    expect(build(newDraft({ testId: 'Bad_Id' })).problems.testId).toMatch(/lowercase/);
    expect(build(newDraft({ testId: 'settings' })).problems.testId).toMatch(/settings/);
    expect(build(newDraft({ testId: 'glm-candidate' })).problems.testId).toBe(
      'A test with this id already exists.',
    );
    // An edit keeps its id, so the id is not checked.
    expect(build(newDraft({ testId: 'glm-candidate' }), { creating: false }).problems).toEqual({});
  });

  it('asks for a route on the source model, and another model for a router', () => {
    expect(build(newDraft({ targetRouteId: '' })).problems.targetRouteId).toBe(
      'On the source model, choose the route to copy to.',
    );
    expect(build(newDraft({ targetModel: 'qwen3-admin', targetRouteId: '' })).problems).toEqual({});
    expect(build(newDraft({ targetMode: 'router' })).problems.targetModel).toBe(
      'A router target must be another model than the source.',
    );
    const router = build(newDraft({ targetMode: 'router', targetModel: 'qwen3-admin' }));
    expect(router.problems).toEqual({});
    expect(router.payload.target).toEqual({ mode: 'router', model: 'qwen3-admin', route_id: null });
  });

  it('keeps the rate, caps and expiry inside what the gateway allows', () => {
    expect(build(newDraft({ ratePercent: '0' })).problems.ratePercent).toBeDefined();
    expect(build(newDraft({ ratePercent: '100.5' })).problems.ratePercent).toBeDefined();
    expect(build(newDraft({ ratePercent: '100' })).problems.ratePercent).toBeUndefined();
    expect(build(newDraft({ maxInFlight: '65' })).problems.maxInFlight).toBe(
      'A whole number from 1 to 64.',
    );
    expect(build(newDraft({ timeoutS: '901' })).problems.timeoutS).toBeDefined();
    expect(
      build(newDraft({ includeRoles: ['free'], excludeRoles: ['free'] })).problems.excludeRoles,
    ).toBeDefined();

    const past = toLocalInput(new Date(NOW - DAY_MS));
    const farAhead = toLocalInput(new Date(NOW + 31 * DAY_MS));
    expect(build(newDraft({ running: true, expiresAt: past })).problems.expiresAt).toBe(
      'A running test needs an expiry in the future.',
    );
    expect(build(newDraft({ running: true, expiresAt: farAhead })).problems.expiresAt).toBe(
      'A test runs for at most 30 days.',
    );
    // A stopped test may keep any expiry.
    expect(build(newDraft({ expiresAt: past })).problems).toEqual({});
  });

  it('sends an expiry left as loaded exactly as stored, not cut to the minute', () => {
    const stored = mirrorTest({ expires_at: '2026-12-08T09:41:27.512000Z' });
    const draft = draftFrom(stored, MIRROR_LIMITS, false);

    const kept = build(draft, {
      creating: false,
      expectedVersion: stored.version,
      storedExpiresAt: stored.expires_at,
    });
    expect(kept.payload.expires_at).toBe('2026-12-08T09:41:27.512000Z');

    const moved = build(
      { ...draft, expiresAt: toLocalInput(new Date(NOW + 5 * DAY_MS)) },
      { creating: false, expectedVersion: stored.version, storedExpiresAt: stored.expires_at },
    );
    expect(moved.payload.expires_at).not.toBe(stored.expires_at);
  });

  it('offers an expired test the default expiry when it is started again', () => {
    const expired = mirrorTest({ expires_at: '2026-01-01T00:00:00Z' });
    const draft = draftFrom(expired, MIRROR_LIMITS, true);
    expect(draft.running).toBe(true);
    expect(new Date(draft.expiresAt).getTime()).toBeGreaterThan(Date.now());
  });
});

describe('routeOptionLabel', () => {
  it('says which routes serve users, are staging, or are disabled', () => {
    expect(routeOptionLabel(ROUTES[0])).toBe('glm-4.7:zai-api (zai, weight 1, serves users)');
    expect(routeOptionLabel(ROUTES[1])).toBe(`${CANDIDATE_ROUTE} (vllm, weight 0)`);
    expect(routeOptionLabel(ROUTES[2])).toBe('glm-4.7:staging-api (staging, staging, weight 0)');
    expect(routeOptionLabel(ROUTES[3])).toBe('glm-4.7:old-api (vllm, weight 0, disabled)');
  });
});

describe('TrafficMirrorEditor', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(listTrafficMirrors).mockResolvedValue(mirrorList());
    vi.mocked(listProviderRoutes).mockResolvedValue({ provider_options: [], routes: ROUTES });
    vi.mocked(listModelVisibility).mockResolvedValue({
      models: [
        {
          model_id: SOURCE_MODEL,
          baseline_required_role: 'free',
          override_required_role: null,
          effective_required_role: 'free',
        },
        {
          model_id: 'qwen3-admin',
          baseline_required_role: 'admin',
          override_required_role: null,
          effective_required_role: 'admin',
        },
      ],
    });
  });

  afterEach(() => {
    cleanup();
  });

  async function openNew() {
    render(<TrafficMirrorsTab />);
    await screen.findByRole('table', { name: 'Mirror tests' });
    // The pickers fill once the routes have loaded.
    await waitFor(() => expect(listProviderRoutes).toHaveBeenCalled());
    fireEvent.click(screen.getByRole('button', { name: 'New test' }));
    return screen.findByRole('dialog', { name: 'New mirror test' });
  }

  async function openEdit() {
    render(<TrafficMirrorsTab />);
    await screen.findByRole('table', { name: 'Mirror tests' });
    fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
    return screen.findByRole('dialog', { name: 'Edit mirror test glm-candidate' });
  }

  const savedPayloads = () =>
    vi.mocked(saveTrafficMirror).mock.calls.map((call) => call[1] as SaveTrafficMirrorPayload);

  it('offers weight-0 and staging routes, and flags a disabled route or one serving users', async () => {
    const editor = await openNew();
    chooseOption('Source model', SOURCE_MODEL, editor);
    chooseOption('Target model', SOURCE_MODEL, editor);

    openOptions(within(editor).getByRole('combobox', { name: 'Target route' }));
    expect(optionLabels()).toEqual([
      `${CANDIDATE_ROUTE} (vllm, weight 0)`,
      'glm-4.7:old-api (vllm, weight 0, disabled)',
      'glm-4.7:staging-api (staging, staging, weight 0)',
      'glm-4.7:zai-api (zai, weight 1, serves users)',
    ]);
    fireEvent.click(screen.getByRole('option', { name: /old-api/ }));
    expect(within(editor).getByText(/This route is disabled/)).toBeInTheDocument();

    chooseOption('Target route', /zai-api/, editor);
    expect(within(editor).getByText(/This route takes users' traffic/)).toBeInTheDocument();
    expect(within(editor).getByText(/apply to each gateway process/)).toBeInTheDocument();
  });

  it('offers a weighted pick only on another model', async () => {
    const editor = await openNew();
    chooseOption('Source model', SOURCE_MODEL, editor);
    chooseOption('Target model', 'qwen3-admin', editor);

    openOptions(within(editor).getByRole('combobox', { name: 'Target route' }));
    expect(optionLabels()).toEqual([
      'Weighted pick among its live routes',
      'qwen3-admin:a-api (vllm, weight 1, serves users)',
    ]);
  });

  it('warns when a router target is a model users may use', async () => {
    const editor = await openNew();
    chooseOption('Copies go to', "Another model's router", editor);
    chooseOption('Target model', `${SOURCE_MODEL} (users may use it)`, editor);

    expect(
      within(editor).getByText(/A router target must be a model only administrators may use/),
    ).toBeInTheDocument();
  });

  it('creates a stopped test from the form', async () => {
    vi.mocked(saveTrafficMirror).mockResolvedValue(mirrorTest({ test_id: 'candidate-b' }));
    const editor = await openNew();

    fireEvent.change(within(editor).getByLabelText('Test id'), {
      target: { value: 'Candidate-B ' },
    });
    fireEvent.change(within(editor).getByLabelText('Name'), {
      target: { value: 'Candidate B' },
    });
    chooseOption('Source model', SOURCE_MODEL, editor);
    chooseOption('Target model', SOURCE_MODEL, editor);
    chooseOption('Target route', new RegExp(CANDIDATE_ROUTE), editor);
    fireEvent.change(within(editor).getByLabelText('Share sampled (%)'), {
      target: { value: '10' },
    });
    fireEvent.click(within(editor).getByRole('button', { name: 'Save stopped' }));

    await waitFor(() => expect(saveTrafficMirror).toHaveBeenCalledTimes(1));
    const [testId, payload, password] = vi.mocked(saveTrafficMirror).mock.calls[0];
    expect(testId).toBe('candidate-b');
    expect(password).toBeUndefined();
    expect(payload).toMatchObject({
      expected_version: null,
      name: 'Candidate B',
      target: { mode: 'route', model: SOURCE_MODEL, route_id: CANDIDATE_ROUTE },
      rate: 0.1,
      state: 'stopped',
    });
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(toast.success).toHaveBeenCalledWith('Saved candidate-b');
  });

  it('marks what to fix and saves nothing', async () => {
    const editor = await openNew();

    fireEvent.click(within(editor).getByRole('button', { name: 'Save stopped' }));

    expect(within(editor).getByText('Fix the fields marked above to save.')).toBeInTheDocument();
    expect(within(editor).getByText('Give the test a name.')).toBeInTheDocument();
    expect(
      within(editor).getByText('Choose the model whose requests are copied.'),
    ).toBeInTheDocument();
    expect(saveTrafficMirror).not.toHaveBeenCalled();
  });

  it('keeps the draft when another save got there first, and replaces that version knowingly', async () => {
    vi.mocked(saveTrafficMirror)
      .mockRejectedValueOnce(
        new APIError('UNKNOWN_ERROR', 'glm-candidate changed since it was loaded; reload it', 409),
      )
      .mockResolvedValueOnce(mirrorTest({ name: 'My name', version: 8 }));
    vi.mocked(getTrafficMirror).mockResolvedValue(
      mirrorTest({ name: 'Their name', version: 7, updated_by: 'other@example.com' }),
    );
    const editor = await openEdit();

    fireEvent.change(within(editor).getByLabelText('Name'), { target: { value: 'My name' } });
    fireEvent.click(within(editor).getByRole('button', { name: 'Save stopped' }));

    expect(
      await within(editor).findByText(/Another save changed this test since you opened it/),
    ).toHaveTextContent('now version 7, by other@example.com');
    expect(
      within(editor).getByText('glm-candidate changed since it was loaded; reload it'),
    ).toBeInTheDocument();
    expect(within(editor).getByLabelText('Name')).toHaveValue('My name');

    fireEvent.click(within(editor).getByRole('button', { name: 'Save stopped' }));

    await waitFor(() => expect(saveTrafficMirror).toHaveBeenCalledTimes(2));
    expect(savedPayloads().map((payload) => payload.expected_version)).toEqual([3, 7]);
    expect(savedPayloads()[1].name).toBe('My name');
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
  });

  it('loads the stored test in place of the draft when asked', async () => {
    vi.mocked(saveTrafficMirror).mockRejectedValueOnce(
      new APIError('UNKNOWN_ERROR', 'glm-candidate changed since it was loaded; reload it', 409),
    );
    vi.mocked(getTrafficMirror).mockResolvedValue(mirrorTest({ name: 'Their name', version: 7 }));
    const editor = await openEdit();

    fireEvent.change(within(editor).getByLabelText('Name'), { target: { value: 'My name' } });
    fireEvent.click(within(editor).getByRole('button', { name: 'Save stopped' }));
    fireEvent.click(await within(editor).findByRole('button', { name: 'Load the stored test' }));

    await waitFor(() => expect(within(editor).getByLabelText('Name')).toHaveValue('Their name'));
    expect(within(editor).queryByText(/Another save changed this test/)).not.toBeInTheDocument();
  });

  it('creates the test anew from the draft when it was deleted meanwhile', async () => {
    vi.mocked(saveTrafficMirror)
      .mockRejectedValueOnce(new APIError('UNKNOWN_ERROR', 'glm-candidate was deleted', 409))
      .mockResolvedValueOnce(mirrorTest({ version: 1 }));
    vi.mocked(getTrafficMirror).mockRejectedValue(
      new APIError('UNKNOWN_ERROR', 'No mirror test glm-candidate', 404),
    );
    const editor = await openEdit();

    fireEvent.click(within(editor).getByRole('button', { name: 'Save stopped' }));
    expect(
      await within(editor).findByText(/This test was deleted since you opened it/),
    ).toBeInTheDocument();
    fireEvent.click(within(editor).getByRole('button', { name: 'Save stopped' }));

    await waitFor(() => expect(saveTrafficMirror).toHaveBeenCalledTimes(2));
    expect(savedPayloads().map((payload) => payload.expected_version)).toEqual([3, null]);
  });

  it('asks to confirm a save that runs the test; Escape then cancels only the confirmation', async () => {
    vi.mocked(saveTrafficMirror).mockRejectedValueOnce(
      new APIError(
        'ADMIN_CONFIRMATION_REQUIRED',
        'Starting a mirror test needs your confirmation.',
        403,
      ),
    );
    const editor = await openEdit();

    fireEvent.click(within(editor).getByLabelText(/Run the test/));
    fireEvent.click(within(editor).getByRole('button', { name: 'Save and run' }));
    const dialog = await screen.findByRole('dialog', {
      name: 'Save and run mirror test glm-candidate?',
    });
    expect(savedPayloads()[0].state).toBe('running');

    fireEvent.keyDown(window, { key: 'Escape' });

    await waitFor(() => expect(dialog).not.toBeInTheDocument());
    expect(
      screen.getByRole('dialog', { name: 'Edit mirror test glm-candidate' }),
    ).toBeInTheDocument();

    fireEvent.keyDown(window, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
  });

  it('takes typed model and route ids when the routes cannot be loaded', async () => {
    vi.mocked(listProviderRoutes).mockRejectedValue(new Error('routes unavailable'));
    const editor = await openNew();

    expect(within(editor).getByText(/The routes could not be loaded/)).toBeInTheDocument();
    expect(within(editor).getByLabelText('Source model').tagName).toBe('INPUT');
    expect(within(editor).getByLabelText('Target route').tagName).toBe('INPUT');
  });
});
