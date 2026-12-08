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

vi.mock('@/components/providers/TwoFactorProvider', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/components/providers/TwoFactorProvider')>()),
  useTwoFactor: () => ({ status: { enabled: false }, isPending: false, refresh: vi.fn() }),
}));

import toast from 'react-hot-toast';
import {
  getExperiment,
  listExperiments,
  listModelVisibility,
  listProviderRoutes,
  saveExperiment,
  type AdminModelVisibilityItem,
  type SaveExperimentPayload,
} from '@/lib/api/admin';
import { APIError } from '@/lib/utils/errors';
import { chooseOption, openOptions, optionLabels } from '@/test-utils/select';
import {
  CANDIDATE_ROUTE,
  EXPERIMENT_LIMITS,
  SOURCE_MODEL,
  makeExperiment,
  makeExperimentList,
  makeRoute,
} from '@/test-utils/experiments';

import {
  buildPayload,
  draftFrom,
  routeOptionLabel,
  sharedEndpoint,
  surfacesForMode,
  toLocalInput,
  type ExperimentDraft,
} from './ExperimentEditor';
import { ExperimentsTab } from './ExperimentsTab';

const DAY_MS = 86_400_000;
const NOW = Date.parse('2026-12-05T12:00:00Z');

const ROUTES = [
  makeRoute(SOURCE_MODEL, 'glm-4.7:zai-api', { provider: 'zai', effective_weight: 1 }),
  makeRoute(SOURCE_MODEL, CANDIDATE_ROUTE),
  makeRoute(SOURCE_MODEL, 'glm-4.7:staging-api', { provider: 'staging' }),
  makeRoute(SOURCE_MODEL, 'glm-4.7:old-api', { disabled: true }),
  makeRoute('qwen3-admin', 'qwen3-admin:a-api', { effective_weight: 1 }),
];

function visibilityItem(
  modelId: string,
  role: AdminModelVisibilityItem['effective_required_role'],
  reservedFor?: string[],
): AdminModelVisibilityItem {
  return {
    model_id: modelId,
    baseline_required_role: role,
    override_required_role: null,
    effective_required_role: role,
    ...(reservedFor ? { reserved_for: reservedFor } : {}),
  };
}

const VISIBILITY = [visibilityItem(SOURCE_MODEL, 'free'), visibilityItem('qwen3-admin', 'admin')];

function newDraft(changes: Partial<ExperimentDraft> = {}): ExperimentDraft {
  return {
    ...draftFrom(null, EXPERIMENT_LIMITS, false),
    experimentId: 'new-experiment',
    name: 'New experiment',
    sourceModel: SOURCE_MODEL,
    targetModel: SOURCE_MODEL,
    targetRouteId: CANDIDATE_ROUTE,
    expiresAt: toLocalInput(new Date(NOW + 3 * DAY_MS)),
    ...changes,
  };
}

function build(draft: ExperimentDraft, options: Partial<Parameters<typeof buildPayload>[1]> = {}) {
  return buildPayload(draft, {
    creating: true,
    expectedVersion: null,
    limits: EXPERIMENT_LIMITS,
    existingIds: ['glm-candidate'],
    now: NOW,
    ...options,
  });
}

/** A stored experiment that also copies an API this release does not know. */
function withUnknownSurface() {
  const stored = makeExperiment();
  (stored.filters.surfaces as string[]).push('embeddings');
  return stored;
}

describe('buildPayload', () => {
  it('turns a new experiment into the save the gateway takes', () => {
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
      name: 'New experiment',
      source_model: SOURCE_MODEL,
      variant: {
        kind: 'engine',
        target: { mode: 'route', model: SOURCE_MODEL, route_id: CANDIDATE_ROUTE },
      },
      rate: 0.025,
      salt: null,
      state: 'stopped',
      caps: { max_in_flight: 4, daily_budget_usd: null, daily_requests: 5000, timeout_s: 300 },
    });
    expect(payload.filters.exclude_users).toEqual(['user-1', 'user-2']);
    expect(payload.filters.max_prompt_chars).toBe(20000);
    expect(payload.filters.surfaces).toEqual(['chat', 'completions', 'messages', 'responses']);
    expect(Date.parse(payload.expires_at ?? '')).toBe(
      new Date(toLocalInput(new Date(NOW + 3 * DAY_MS))).getTime(),
    );
  });

  it('refuses an id the gateway would refuse, or one already taken', () => {
    expect(build(newDraft({ experimentId: 'Bad_Id' })).problems.experimentId).toMatch(/lowercase/);
    expect(build(newDraft({ experimentId: 'settings' })).problems.experimentId).toMatch(/settings/);
    expect(build(newDraft({ experimentId: 'glm-candidate' })).problems.experimentId).toBe(
      'An experiment with this id already exists.',
    );
    // An edit keeps its id, so the id is not checked.
    expect(
      build(newDraft({ experimentId: 'glm-candidate' }), { creating: false }).problems,
    ).toEqual({});
  });

  it('asks for a route on the source model, and another model for a router', () => {
    expect(build(newDraft({ targetRouteId: '' })).problems.targetRouteId).toBe(
      'On the source model, choose the route to send shadows to.',
    );
    expect(build(newDraft({ targetModel: 'qwen3-admin', targetRouteId: '' })).problems).toEqual({});
    expect(build(newDraft({ targetModel: '', targetRouteId: '' })).problems.targetModel).toBe(
      'Choose where the shadows go.',
    );
    expect(build(newDraft({ targetMode: 'router' })).problems.targetModel).toBe(
      'A router target must be another model than the source.',
    );
    const router = build(
      newDraft({
        targetMode: 'router',
        targetModel: 'qwen3-admin',
        surfaces: ['chat', 'completions', 'responses'],
      }),
    );
    expect(router.problems).toEqual({});
    expect(router.payload.variant).toEqual({
      kind: 'engine',
      target: { mode: 'router', model: 'qwen3-admin', route_id: null },
    });
  });

  it("adds a prompt variant's text as typed, and a text of only whitespace adds nothing", () => {
    const { payload, problems } = build(
      newDraft({
        kind: 'prompt',
        systemText: '  \n ',
        userText: 'Be concise.\n',
        userAt: 'start',
      }),
    );

    expect(problems).toEqual({});
    expect(payload.variant).toEqual({
      kind: 'prompt',
      target: { mode: 'route', model: SOURCE_MODEL, route_id: CANDIDATE_ROUTE },
      system: null,
      user: { at: 'start', text: 'Be concise.\n' },
    });
    // An engine variant sends no edits, whatever the hidden fields hold.
    expect(build(newDraft({ userText: 'Be concise.' })).payload.variant).toEqual({
      kind: 'engine',
      target: { mode: 'route', model: SOURCE_MODEL, route_id: CANDIDATE_ROUTE },
    });
  });

  it('asks a prompt variant for some text, at most 2,000 characters a part', () => {
    expect(build(newDraft({ kind: 'prompt' })).problems).toEqual({
      userText: 'Add text to the system prompt, the user message or both.',
    });
    const long = build(newDraft({ kind: 'prompt', systemText: 'x'.repeat(2001), userText: 'y' }));
    expect(long.problems).toEqual({ systemText: 'At most 2,000 characters.' });
    // Counted as the gateway counts them: an emoji is one character, not two.
    expect(build(newDraft({ kind: 'prompt', userText: '🙂'.repeat(2000) })).problems).toEqual({});
    expect(build(newDraft({ kind: 'prompt', userText: '🙂'.repeat(2001) })).problems).toEqual({
      userText: 'At most 2,000 characters.',
    });
  });

  it("lets a prompt variant take a weighted pick among the source's own routes", () => {
    const own = build(newDraft({ kind: 'prompt', targetRouteId: '', userText: 'Be concise.' }));

    expect(own.problems).toEqual({});
    expect(own.payload.variant.target).toEqual({
      mode: 'route',
      model: SOURCE_MODEL,
      route_id: null,
    });
  });

  it('loads a stored prompt variant and saves it back unchanged', () => {
    const stored = makeExperiment({
      variant: {
        kind: 'prompt',
        target: { mode: 'route', model: SOURCE_MODEL, route_id: CANDIDATE_ROUTE },
        system: { at: 'start', text: 'Answer formally.' },
        user: null,
      },
    });
    const draft = draftFrom(stored, EXPERIMENT_LIMITS, false);

    expect([draft.kind, draft.systemText, draft.systemAt, draft.userText]).toEqual([
      'prompt',
      'Answer formally.',
      'start',
      '',
    ]);
    const { payload } = build(draft, { creating: false, expectedVersion: stored.version });
    expect(payload.variant).toEqual(stored.variant);
  });

  it("asks for at least one API, and saves those checked in the console's order", () => {
    expect(build(newDraft({ surfaces: [] })).problems.surfaces).toBe('Choose at least one API.');
    expect(build(newDraft({ surfaces: ['responses', 'chat'] })).payload.filters.surfaces).toEqual([
      'chat',
      'responses',
    ]);
  });

  it('refuses Messages for a router target, which the Messages API never uses', () => {
    const router = { targetMode: 'router' as const, targetModel: 'qwen3-admin', targetRouteId: '' };
    expect(build(newDraft({ ...router, surfaces: ['chat', 'messages'] })).problems.surfaces).toBe(
      'A router target takes no Messages requests: the Messages API sends each request to one route, without a router.',
    );
    expect(build(newDraft({ ...router, surfaces: ['chat', 'responses'] })).problems).toEqual({});
    // A route target takes every API.
    expect(build(newDraft({ surfaces: ['messages'] })).problems).toEqual({});
  });

  it('keeps an API this release does not know, after the ones it does', () => {
    const draft = draftFrom(withUnknownSurface(), EXPERIMENT_LIMITS, false);
    expect(draft.surfaces).toEqual(['chat', 'completions', 'messages', 'responses', 'embeddings']);

    expect(
      build(newDraft({ surfaces: ['embeddings', 'responses'] })).payload.filters.surfaces,
    ).toEqual(['responses', 'embeddings']);
  });

  it('keeps the APIs in step with what the target mode serves', () => {
    const every = ['chat', 'completions', 'messages', 'responses'];
    // Every API the old mode served becomes every API the new one serves.
    expect(surfacesForMode(every, 'route', 'router')).toEqual(['chat', 'completions', 'responses']);
    expect(surfacesForMode(['chat', 'completions', 'responses'], 'router', 'route')).toEqual(every);
    // A choice of some is kept, less what the new mode cannot take.
    expect(surfacesForMode(['messages', 'chat'], 'route', 'router')).toEqual(['chat']);
    expect(surfacesForMode(['chat'], 'router', 'route')).toEqual(['chat']);
    // An API this console does not know stays.
    expect(surfacesForMode([...every, 'embeddings'], 'route', 'router')).toEqual([
      'chat',
      'completions',
      'responses',
      'embeddings',
    ]);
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
      'A running experiment needs an expiry in the future.',
    );
    expect(build(newDraft({ running: true, expiresAt: farAhead })).problems.expiresAt).toBe(
      'An experiment runs for at most 30 days.',
    );
    expect(build(newDraft({ expiresAt: '' })).problems.expiresAt).toBe(
      'Choose when the experiment stops.',
    );
    // A stopped experiment may keep any expiry.
    expect(build(newDraft({ expiresAt: past })).problems).toEqual({});
  });

  it('sends an expiry left as loaded exactly as stored, not cut to the minute', () => {
    const stored = makeExperiment({ expires_at: '2026-12-08T09:41:27.512000Z' });
    const draft = draftFrom(stored, EXPERIMENT_LIMITS, false);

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

  it('offers an expired experiment the default expiry when it is started again', () => {
    const expired = makeExperiment({ expires_at: '2026-01-01T00:00:00Z' });
    const draft = draftFrom(expired, EXPERIMENT_LIMITS, true);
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

describe('sharedEndpoint', () => {
  const shared = makeRoute('lab-router', 'lab-router:a-api', { endpoint_id: 'glm-4.7:zai-api' });
  const own = makeRoute('lab-router', 'lab-router:b-api');

  it("names the target's route whose endpoint id a model users reach also has", () => {
    expect(
      sharedEndpoint(
        'lab-router',
        [...ROUTES, own, shared],
        [...VISIBILITY, visibilityItem('lab-router', 'admin')],
      ),
    ).toEqual({ route: shared, userModel: SOURCE_MODEL });
  });

  it('counts a model reserved for an application as one users reach, whatever its role', () => {
    const reserved = makeRoute('agent-model', 'agent-model:x-api', {
      endpoint_id: 'lab-router:b-api',
    });
    expect(
      sharedEndpoint(
        'lab-router',
        [own, reserved],
        [
          visibilityItem('lab-router', 'admin'),
          visibilityItem('agent-model', 'admin', ['agent.example.com']),
        ],
      ),
    ).toEqual({ route: own, userModel: 'agent-model' });
  });

  it('finds no clash with an admin-only model, or among endpoint ids of its own', () => {
    expect(sharedEndpoint('lab-router', [...ROUTES, own], VISIBILITY)).toBeNull();
    const adminOnly = makeRoute('qwen3-admin', 'qwen3-admin:b-api', {
      endpoint_id: 'lab-router:b-api',
    });
    expect(sharedEndpoint('lab-router', [own, adminOnly], VISIBILITY)).toBeNull();
  });
});

describe('ExperimentEditor', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(listExperiments).mockResolvedValue(makeExperimentList());
    vi.mocked(listProviderRoutes).mockResolvedValue({ provider_options: [], routes: ROUTES });
    vi.mocked(listModelVisibility).mockResolvedValue({ models: VISIBILITY });
  });

  afterEach(() => {
    cleanup();
  });

  async function openNew() {
    render(<ExperimentsTab />);
    await screen.findByRole('table', { name: 'Experiments' });
    // The pickers fill once the routes have loaded.
    await waitFor(() => expect(listProviderRoutes).toHaveBeenCalled());
    fireEvent.click(screen.getByRole('button', { name: 'New experiment' }));
    return screen.findByRole('dialog', { name: 'New experiment' });
  }

  async function openEdit() {
    render(<ExperimentsTab />);
    await screen.findByRole('table', { name: 'Experiments' });
    fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
    return screen.findByRole('dialog', { name: 'Edit experiment glm-candidate' });
  }

  /** Fills in a new experiment that sends shadows to the candidate route. */
  function fillNew(editor: HTMLElement, experimentId = 'Candidate-B ') {
    fireEvent.change(within(editor).getByLabelText('Experiment id'), {
      target: { value: experimentId },
    });
    fireEvent.change(within(editor).getByLabelText('Name'), {
      target: { value: 'Candidate B' },
    });
    chooseOption('Source model', SOURCE_MODEL, editor);
    chooseOption('Target model', SOURCE_MODEL, editor);
    chooseOption('Target route', new RegExp(CANDIDATE_ROUTE), editor);
  }

  function apiCheckbox(editor: HTMLElement, name: RegExp) {
    return within(within(editor).getByRole('group', { name: 'APIs' })).getByRole('checkbox', {
      name,
    });
  }

  const savedPayloads = () =>
    vi.mocked(saveExperiment).mock.calls.map((call) => call[1] as SaveExperimentPayload);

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

  it('offers the engine and prompt kinds, and says what each changes', async () => {
    const editor = await openNew();

    expect(within(editor).getByRole('combobox', { name: 'Kind' })).toHaveTextContent(
      'Engine: another route, model or router',
    );
    expect(
      within(editor).getByText(/An engine variant sends the shadow upstream elsewhere/),
    ).toBeInTheDocument();
    expect(within(editor).queryByLabelText('Add to the last user message')).toBeNull();
    openOptions(within(editor).getByRole('combobox', { name: 'Kind' }));
    expect(optionLabels()).toEqual([
      'Engine: another route, model or router',
      "Prompt: add text to the shadow's prompt",
    ]);

    chooseOption('Kind', "Prompt: add text to the shadow's prompt", editor);

    expect(
      within(editor).getByText(/A prompt variant adds text to the shadow's prompt/),
    ).toBeInTheDocument();
    expect(within(editor).getByLabelText('Add to the system prompt')).toBeInTheDocument();
    expect(within(editor).getByLabelText('Add to the last user message')).toBeInTheDocument();
  });

  it("creates a prompt experiment, and offers it the source's own routes by weight", async () => {
    vi.mocked(saveExperiment).mockResolvedValue(makeExperiment({ experiment_id: 'concise' }));
    const editor = await openNew();
    fillNew(editor, 'concise');
    chooseOption('Kind', "Prompt: add text to the shadow's prompt", editor);

    fireEvent.click(within(editor).getByRole('button', { name: 'Save stopped' }));
    expect(
      within(editor).getByText('Add text to the system prompt, the user message or both.'),
    ).toBeInTheDocument();
    expect(saveExperiment).not.toHaveBeenCalled();

    chooseOption('Target route', 'Weighted pick among its live routes', editor);
    expect(
      within(editor).getByText(/A weighted pick among glm-4.7's live routes/),
    ).toBeInTheDocument();
    fireEvent.change(within(editor).getByLabelText('Add to the last user message'), {
      target: { value: 'Be concise.' },
    });
    chooseOption('Where in the system prompt', 'At the start', editor);
    fireEvent.click(within(editor).getByRole('button', { name: 'Save stopped' }));

    await waitFor(() => expect(saveExperiment).toHaveBeenCalledTimes(1));
    expect(savedPayloads()[0].variant).toEqual({
      kind: 'prompt',
      target: { mode: 'route', model: SOURCE_MODEL, route_id: null },
      system: null,
      user: { at: 'end', text: 'Be concise.' },
    });
  });

  it('warns when a router target is a model users may use', async () => {
    const editor = await openNew();
    chooseOption('Shadows go to', "Another model's router", editor);
    chooseOption('Target model', `${SOURCE_MODEL} (users may use it)`, editor);

    expect(
      within(editor).getByText(/A router target must be a model only administrators may use/),
    ).toBeInTheDocument();
  });

  it('takes Messages off a router target, and gives it back to a route target', async () => {
    vi.mocked(saveExperiment).mockResolvedValue(makeExperiment({ experiment_id: 'candidate-b' }));
    const editor = await openNew();
    expect(apiCheckbox(editor, /^Messages/)).toBeChecked();

    chooseOption('Shadows go to', "Another model's router", editor);
    const messages = apiCheckbox(editor, /^Messages/);
    expect(messages).not.toBeChecked();
    expect(messages).toBeDisabled();
    expect(apiCheckbox(editor, /^Chat completions/)).toBeChecked();
    expect(
      within(editor).getByText(/A router target takes no Messages requests/),
    ).toBeInTheDocument();

    chooseOption('Shadows go to', 'A route, run on its own', editor);
    expect(apiCheckbox(editor, /^Messages/)).toBeChecked();
    expect(apiCheckbox(editor, /^Messages/)).toBeEnabled();
  });

  it('names the route of a router target that shares an endpoint id with a model users reach', async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: [],
      routes: [
        ...ROUTES,
        makeRoute('qwen3-admin', 'qwen3-admin:shared-api', { endpoint_id: 'glm-4.7:zai-api' }),
      ],
    });
    const editor = await openNew();
    chooseOption('Shadows go to', "Another model's router", editor);
    chooseOption('Target model', 'qwen3-admin', editor);

    expect(within(editor).getByText(/has the endpoint id/)).toHaveTextContent(
      "qwen3-admin's route qwen3-admin:shared-api has the endpoint id glm-4.7:zai-api, which a route of glm-4.7 also has, and users reach glm-4.7.",
    );
  });

  it('creates a stopped experiment from the form', async () => {
    vi.mocked(saveExperiment).mockResolvedValue(makeExperiment({ experiment_id: 'candidate-b' }));
    const editor = await openNew();

    fillNew(editor);
    fireEvent.change(within(editor).getByLabelText('Share sampled (%)'), {
      target: { value: '10' },
    });
    fireEvent.click(within(editor).getByRole('button', { name: 'Save stopped' }));

    await waitFor(() => expect(saveExperiment).toHaveBeenCalledTimes(1));
    const [experimentId, payload, password] = vi.mocked(saveExperiment).mock.calls[0];
    expect(experimentId).toBe('candidate-b');
    expect(password).toBeUndefined();
    expect(payload).toMatchObject({
      expected_version: null,
      name: 'Candidate B',
      variant: {
        kind: 'engine',
        target: { mode: 'route', model: SOURCE_MODEL, route_id: CANDIDATE_ROUTE },
      },
      rate: 0.1,
      state: 'stopped',
      filters: { surfaces: ['chat', 'completions', 'messages', 'responses'] },
    });
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(toast.success).toHaveBeenCalledWith('Saved candidate-b');
  });

  it('copies only the APIs checked, and asks for one when none is', async () => {
    vi.mocked(saveExperiment).mockResolvedValue(makeExperiment({ experiment_id: 'candidate-b' }));
    const editor = await openNew();
    fillNew(editor);

    for (const name of [/^Chat completions/, /^Completions/, /^Messages/, /^Responses/]) {
      const box = apiCheckbox(editor, name);
      expect(box).toBeChecked();
      fireEvent.click(box);
    }
    fireEvent.click(within(editor).getByRole('button', { name: 'Save stopped' }));

    expect(within(editor).getByText('Choose at least one API.')).toBeInTheDocument();
    expect(saveExperiment).not.toHaveBeenCalled();

    fireEvent.click(apiCheckbox(editor, /^Responses/));
    fireEvent.click(within(editor).getByRole('button', { name: 'Save stopped' }));

    await waitFor(() => expect(saveExperiment).toHaveBeenCalledTimes(1));
    expect(savedPayloads()[0].filters.surfaces).toEqual(['responses']);
  });

  it('keeps an API this console does not know when it saves', async () => {
    vi.mocked(listExperiments).mockResolvedValue(
      makeExperimentList({ experiments: [withUnknownSurface()] }),
    );
    vi.mocked(saveExperiment).mockResolvedValue(makeExperiment({ version: 4 }));
    const editor = await openEdit();

    expect(
      within(editor).getByText(
        /Also embeddings, which this console does not know; saving keeps them/,
      ),
    ).toBeInTheDocument();
    fireEvent.click(within(editor).getByRole('button', { name: 'Save stopped' }));

    await waitFor(() => expect(saveExperiment).toHaveBeenCalledTimes(1));
    expect(savedPayloads()[0].filters.surfaces).toEqual([
      'chat',
      'completions',
      'messages',
      'responses',
      'embeddings',
    ]);
  });

  it('marks what to fix and saves nothing', async () => {
    const editor = await openNew();

    fireEvent.click(within(editor).getByRole('button', { name: 'Save stopped' }));

    expect(within(editor).getByText('Fix the fields marked above to save.')).toBeInTheDocument();
    expect(within(editor).getByText('Give the experiment a name.')).toBeInTheDocument();
    expect(
      within(editor).getByText('Choose the model whose requests are copied.'),
    ).toBeInTheDocument();
    expect(within(editor).getByText('Choose where the shadows go.')).toBeInTheDocument();
    expect(saveExperiment).not.toHaveBeenCalled();
  });

  it('keeps the draft when another save got there first, and replaces that version knowingly', async () => {
    vi.mocked(saveExperiment)
      .mockRejectedValueOnce(
        new APIError('UNKNOWN_ERROR', 'glm-candidate changed since it was loaded; reload it', 409),
      )
      .mockResolvedValueOnce(makeExperiment({ name: 'My name', version: 8 }));
    vi.mocked(getExperiment).mockResolvedValue(
      makeExperiment({ name: 'Their name', version: 7, updated_by: 'other@example.com' }),
    );
    const editor = await openEdit();

    fireEvent.change(within(editor).getByLabelText('Name'), { target: { value: 'My name' } });
    fireEvent.click(within(editor).getByRole('button', { name: 'Save stopped' }));

    expect(
      await within(editor).findByText(/Another save changed this experiment since you opened it/),
    ).toHaveTextContent('now version 7, by other@example.com');
    expect(
      within(editor).getByText('glm-candidate changed since it was loaded; reload it'),
    ).toBeInTheDocument();
    expect(within(editor).getByLabelText('Name')).toHaveValue('My name');

    fireEvent.click(within(editor).getByRole('button', { name: 'Save stopped' }));

    await waitFor(() => expect(saveExperiment).toHaveBeenCalledTimes(2));
    expect(savedPayloads().map((payload) => payload.expected_version)).toEqual([3, 7]);
    expect(savedPayloads()[1].name).toBe('My name');
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
  });

  it('loads the stored experiment in place of the draft when asked', async () => {
    vi.mocked(saveExperiment).mockRejectedValueOnce(
      new APIError('UNKNOWN_ERROR', 'glm-candidate changed since it was loaded; reload it', 409),
    );
    vi.mocked(getExperiment).mockResolvedValue(makeExperiment({ name: 'Their name', version: 7 }));
    const editor = await openEdit();

    fireEvent.change(within(editor).getByLabelText('Name'), { target: { value: 'My name' } });
    fireEvent.click(within(editor).getByRole('button', { name: 'Save stopped' }));
    fireEvent.click(
      await within(editor).findByRole('button', { name: 'Load the stored experiment' }),
    );

    await waitFor(() => expect(within(editor).getByLabelText('Name')).toHaveValue('Their name'));
    expect(
      within(editor).queryByText(/Another save changed this experiment/),
    ).not.toBeInTheDocument();
  });

  it('creates the experiment anew from the draft when it was deleted meanwhile', async () => {
    vi.mocked(saveExperiment)
      .mockRejectedValueOnce(new APIError('UNKNOWN_ERROR', 'glm-candidate was deleted', 409))
      .mockResolvedValueOnce(makeExperiment({ version: 1 }));
    vi.mocked(getExperiment).mockRejectedValue(
      new APIError('UNKNOWN_ERROR', 'No experiment glm-candidate', 404),
    );
    const editor = await openEdit();

    fireEvent.click(within(editor).getByRole('button', { name: 'Save stopped' }));
    expect(
      await within(editor).findByText(/This experiment was deleted since you opened it/),
    ).toBeInTheDocument();
    fireEvent.click(within(editor).getByRole('button', { name: 'Save stopped' }));

    await waitFor(() => expect(saveExperiment).toHaveBeenCalledTimes(2));
    expect(savedPayloads().map((payload) => payload.expected_version)).toEqual([3, null]);
  });

  it('asks to confirm a save that runs the experiment; Escape then cancels only the confirmation', async () => {
    vi.mocked(saveExperiment).mockRejectedValueOnce(
      new APIError(
        'ADMIN_CONFIRMATION_REQUIRED',
        'Starting an experiment needs your confirmation.',
        403,
      ),
    );
    const editor = await openEdit();

    fireEvent.click(within(editor).getByLabelText(/Run the experiment/));
    fireEvent.click(within(editor).getByRole('button', { name: 'Save and run' }));
    const dialog = await screen.findByRole('dialog', {
      name: 'Save and run experiment glm-candidate?',
    });
    expect(savedPayloads()[0].state).toBe('running');

    fireEvent.keyDown(window, { key: 'Escape' });

    await waitFor(() => expect(dialog).not.toBeInTheDocument());
    expect(
      screen.getByRole('dialog', { name: 'Edit experiment glm-candidate' }),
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
