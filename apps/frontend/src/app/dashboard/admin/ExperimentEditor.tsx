'use client';

import { useEffect, useId, useMemo, useRef, useState, type FormEvent, type ReactNode } from 'react';

import { AdminNotice } from '@/components/features/admin/AdminPrimitives';
import {
  BUTTON_PRIMARY,
  BUTTON_SECONDARY,
  CHECKBOX,
  FIELD_HINT,
  FIELD_INVALID,
  FORM_LABEL,
  NOTICE_ACTION,
  TEXT_FIELD,
} from '@/components/features/admin/adminStyles';
import {
  getExperiment,
  EXPERIMENT_SURFACES,
  MAX_PROMPT_EDIT_CHARS,
  promptEditChars,
  surfacesServedBy,
  type AdminModelVisibilityItem,
  type Experiment,
  type ExperimentLimits,
  type ExperimentPromptEdit,
  type ExperimentSampleBy,
  type ExperimentSourceFilter,
  type ExperimentStreamFilter,
  type ExperimentSurface,
  type ExperimentVariant,
  type ProviderRoute,
  type Role,
  type SaveExperimentPayload,
} from '@/lib/api/admin';
import {
  ROUTER_TAKES_NO_MESSAGES,
  SURFACE_LABELS,
  SURFACE_PATHS,
} from '@/components/features/admin/experimentText';
import { Select, type SelectOption } from '@/components/ui/Select';
import { APIError } from '@/lib/utils/errors';

/** What the tab does when a save meets a stored experiment that changed since it was read. */
export interface ExperimentSaveHooks {
  onConflict: () => Promise<void>;
}

// The gateway's rules for an experiment (serving/config/experiments.py), checked
// here first so a typo is caught before the save; the gateway checks them all
// again and its reason is shown when it refuses.
const EXPERIMENT_ID_RE = /^[a-z0-9](?:[a-z0-9-]{0,46}[a-z0-9])?$/;
const SALT_RE = /^[A-Za-z0-9_-]{1,64}$/;
const MAX_NAME_CHARS = 120;
const MAX_NOTES_CHARS = 2000;
const MAX_PROMPT_CHARS_LIMIT = 100_000_000;
const DAILY_REQUESTS_MAX = 10_000_000;
const DAILY_BUDGET_MAX = 100_000;
const MIN_TIMEOUT_S = 1;

const ROLES: ReadonlyArray<{ value: Role; label: string }> = [
  { value: 'free', label: 'Free' },
  { value: 'pro', label: 'Pro' },
  { value: 'internal', label: 'Internal' },
  { value: 'admin', label: 'Admin' },
];

const SAMPLE_BY_OPTIONS: ReadonlyArray<{
  value: ExperimentSampleBy;
  label: string;
  hint: string;
}> = [
  {
    value: 'conversation',
    label: 'Whole conversations',
    hint: "A sampled conversation is run in shadow whole, so the target's prefix cache sees what production's does.",
  },
  {
    value: 'caller',
    label: 'Every request of a caller',
    hint: 'A sampled caller has every request run in shadow.',
  },
  { value: 'request', label: 'Each request', hint: 'Each request is sampled on its own.' },
];

/**
 * What a variant may change, one option per kind this release can edit. An
 * engine variant sends the shadow upstream elsewhere; everything before the
 * upstream call runs as it did for the user's request. A prompt variant also
 * adds text to the shadow's prompt.
 */
const KIND_OPTIONS: ReadonlyArray<SelectOption<ExperimentVariant['kind']>> = [
  { value: 'engine', label: 'Engine: another route, model or router' },
  { value: 'prompt', label: "Prompt: add text to the shadow's prompt" },
];

const KIND_HINTS: Record<ExperimentVariant['kind'], string> = {
  engine:
    "An engine variant sends the shadow upstream elsewhere; everything before the upstream call runs as it did for the user's request.",
  prompt:
    "A prompt variant adds text to the shadow's prompt and sends it to the target. The user's request runs as they sent it, and is what the shadow is compared with.",
};

const PLACE_OPTIONS: ReadonlyArray<SelectOption<ExperimentPromptEdit['at']>> = [
  { value: 'end', label: 'At the end' },
  { value: 'start', label: 'At the start' },
];

const TARGET_MODE_OPTIONS: ReadonlyArray<SelectOption<'route' | 'router'>> = [
  { value: 'route', label: 'A route, run on its own' },
  { value: 'router', label: "Another model's router" },
];

const STREAM_OPTIONS: ReadonlyArray<SelectOption<ExperimentStreamFilter>> = [
  { value: 'any', label: 'Both' },
  { value: 'stream', label: 'Streamed only' },
  { value: 'non_stream', label: 'Not streamed only' },
];

const SOURCE_OPTIONS: ReadonlyArray<SelectOption<ExperimentSourceFilter>> = [
  { value: 'interactive', label: 'Interactive use' },
  { value: 'batch', label: 'Batches' },
  { value: 'any', label: 'Both' },
];

const PRIORITY_OPTIONS: ReadonlyArray<SelectOption<'lowest' | 'faithful'>> = [
  { value: 'lowest', label: 'Lowest' },
  { value: 'faithful', label: "The user's own" },
];

/**
 * The models a picker offers, with a stored one that is no longer found kept
 * (and marked) so opening an experiment never changes it, and an optional note.
 */
function modelOptions(
  models: readonly string[],
  current: string,
  noteOf?: (model: string) => string | undefined,
): SelectOption[] {
  const options: SelectOption[] = models.map((model) => {
    const note = noteOf?.(model);
    return { value: model, label: note ? `${model} (${note})` : model };
  });
  if (current && !models.includes(current)) {
    options.unshift({ value: current, label: `${current} (not found)` });
  }
  return options;
}

/** The editor's fields as typed, before {@link buildPayload} reads them. */
export interface ExperimentDraft {
  experimentId: string;
  name: string;
  notes: string;
  sourceModel: string;
  kind: ExperimentVariant['kind'];
  targetMode: 'route' | 'router';
  targetModel: string;
  /** `''` for a weighted pick among the target model's live routes. */
  targetRouteId: string;
  /** A prompt variant's text for the system prompt; only whitespace adds none. */
  systemText: string;
  systemAt: ExperimentPromptEdit['at'];
  /** A prompt variant's text for the last user message; only whitespace adds none. */
  userText: string;
  userAt: ExperimentPromptEdit['at'];
  ratePercent: string;
  sampleBy: ExperimentSampleBy;
  /** `''` keeps the stored salt, or gives a new experiment a fresh one. */
  salt: string;
  /**
   * The APIs whose requests are copied. A stored one this release does not
   * know is kept as it is, so saving never drops it.
   */
  surfaces: string[];
  includeRoles: Role[];
  excludeRoles: Role[];
  excludeUsers: string;
  excludeProjects: string;
  excludeOrganizations: string;
  researchConsentOnly: boolean;
  stream: ExperimentStreamFilter;
  source: ExperimentSourceFilter;
  maxPromptChars: string;
  maxInFlight: string;
  dailyBudgetUsd: string;
  dailyRequests: string;
  timeoutS: string;
  priority: 'lowest' | 'faithful';
  storeText: boolean;
  allowSharedCapacity: boolean;
  /** A `datetime-local` value, in the browser's zone. */
  expiresAt: string;
  running: boolean;
}

function pad(value: number): string {
  return String(value).padStart(2, '0');
}

/** An instant as a `datetime-local` value in the browser's zone. */
export function toLocalInput(iso: string | Date): string {
  const at = typeof iso === 'string' ? new Date(iso) : iso;
  return `${at.getFullYear()}-${pad(at.getMonth() + 1)}-${pad(at.getDate())}T${pad(
    at.getHours(),
  )}:${pad(at.getMinutes())}`;
}

/** A `datetime-local` value as an instant, or null when it is not one. */
function fromLocalInput(value: string): Date | null {
  if (!value) return null;
  const at = new Date(value);
  return Number.isNaN(at.getTime()) ? null : at;
}

function formatNumber(value: number): string {
  return String(Number(value.toPrecision(12)));
}

/** The fields for a stored experiment, or a new experiment's defaults. */
export function draftFrom(
  experiment: Experiment | null,
  limits: ExperimentLimits,
  startRunning: boolean,
): ExperimentDraft {
  const defaultExpiry = new Date(Date.now() + limits.default_expiry_days * 86_400_000);
  if (!experiment) {
    return {
      experimentId: '',
      name: '',
      notes: '',
      sourceModel: '',
      kind: 'engine',
      targetMode: 'route',
      targetModel: '',
      targetRouteId: '',
      systemText: '',
      systemAt: 'end',
      userText: '',
      userAt: 'end',
      ratePercent: '1',
      sampleBy: 'conversation',
      salt: '',
      surfaces: surfacesServedBy('route'),
      includeRoles: [],
      excludeRoles: [],
      excludeUsers: '',
      excludeProjects: '',
      excludeOrganizations: '',
      researchConsentOnly: false,
      stream: 'any',
      source: 'interactive',
      maxPromptChars: '',
      maxInFlight: '4',
      dailyBudgetUsd: '10',
      dailyRequests: '',
      timeoutS: '300',
      priority: 'lowest',
      storeText: false,
      allowSharedCapacity: false,
      expiresAt: toLocalInput(defaultExpiry),
      running: false,
    };
  }
  const expired = new Date(experiment.expires_at).getTime() <= Date.now();
  const { target, system, user } = experiment.variant;
  const { filters, caps } = experiment;
  return {
    experimentId: experiment.experiment_id,
    name: experiment.name,
    notes: experiment.notes,
    sourceModel: experiment.source_model,
    kind: experiment.variant.kind,
    targetMode: target.mode,
    targetModel: target.model,
    targetRouteId: target.route_id ?? '',
    systemText: system?.text ?? '',
    systemAt: system?.at ?? 'end',
    userText: user?.text ?? '',
    userAt: user?.at ?? 'end',
    ratePercent: formatNumber(experiment.rate * 100),
    sampleBy: experiment.sample_by,
    salt: '',
    surfaces: [...filters.surfaces],
    includeRoles: [...filters.include_roles],
    excludeRoles: [...filters.exclude_roles],
    excludeUsers: filters.exclude_users.join('\n'),
    excludeProjects: filters.exclude_projects.join('\n'),
    excludeOrganizations: filters.exclude_organizations.join('\n'),
    researchConsentOnly: filters.research_consent_only,
    stream: filters.stream,
    source: filters.source,
    maxPromptChars: filters.max_prompt_chars?.toString() ?? '',
    maxInFlight: String(caps.max_in_flight),
    dailyBudgetUsd: caps.daily_budget_usd === null ? '' : formatNumber(caps.daily_budget_usd),
    dailyRequests: caps.daily_requests?.toString() ?? '',
    timeoutS: formatNumber(caps.timeout_s),
    priority: experiment.priority,
    storeText: experiment.store_text,
    allowSharedCapacity: experiment.allow_shared_capacity,
    // Running an expired experiment again needs an expiry ahead: offer the default.
    expiresAt: toLocalInput(startRunning && expired ? defaultExpiry : experiment.expires_at),
    running: startRunning || experiment.state === 'running',
  };
}

/** The draft's APIs in the order the console lists them, any it does not know last. */
function orderedSurfaces(surfaces: readonly string[]): string[] {
  const known: readonly string[] = EXPERIMENT_SURFACES;
  return [
    ...known.filter((surface) => surfaces.includes(surface)),
    ...surfaces.filter((surface) => !known.includes(surface)),
  ];
}

/**
 * A draft's APIs once its target changes mode *from* one *to* another: every
 * API the new mode serves when the draft had every API the old one served,
 * otherwise the ones the new mode can still take. APIs this console does not
 * know are kept.
 */
export function surfacesForMode(
  surfaces: readonly string[],
  from: ExperimentDraft['targetMode'],
  to: ExperimentDraft['targetMode'],
): string[] {
  const known: readonly string[] = EXPERIMENT_SURFACES;
  const served: readonly string[] = surfacesServedBy(to);
  const unknown = surfaces.filter((surface) => !known.includes(surface));
  if (surfacesServedBy(from).every((surface) => surfaces.includes(surface))) {
    return [...served, ...unknown];
  }
  return surfaces.filter((surface) => served.includes(surface) || !known.includes(surface));
}

/** The edit a prompt variant makes to one part of the prompt, or null when its text adds nothing. */
function promptEdit(text: string, at: ExperimentPromptEdit['at']): ExperimentPromptEdit | null {
  return text.trim() ? { at, text } : null;
}

function ids(text: string): string[] {
  return Array.from(new Set(text.split(/[\s,]+/).filter(Boolean)));
}

function wholeOrNull(text: string, min: number, max: number): number | null | 'invalid' {
  const value = text.trim();
  if (!value) return null;
  if (!/^\d+$/.test(value)) return 'invalid';
  const parsed = Number.parseInt(value, 10);
  return parsed >= min && parsed <= max ? parsed : 'invalid';
}

function numberOrNull(text: string, min: number, max: number): number | null | 'invalid' {
  const value = text.trim();
  if (!value) return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) && parsed >= min && parsed <= max ? parsed : 'invalid';
}

type Problems = Partial<Record<keyof ExperimentDraft, string>>;

/** The save a draft makes, or what is wrong with it. */
export function buildPayload(
  draft: ExperimentDraft,
  {
    creating,
    expectedVersion,
    limits,
    existingIds,
    storedExpiresAt = null,
    now = Date.now(),
  }: {
    creating: boolean;
    expectedVersion: number | null;
    limits: ExperimentLimits;
    existingIds: readonly string[];
    /**
     * The expiry of the stored experiment the draft was loaded from. The field shows
     * minutes only, so an expiry left as loaded is sent exactly as stored
     * rather than cut to the minute.
     */
    storedExpiresAt?: string | null;
    now?: number;
  },
): { payload: SaveExperimentPayload; problems: Problems } {
  const problems: Problems = {};
  if (creating) {
    if (!EXPERIMENT_ID_RE.test(draft.experimentId) || draft.experimentId === 'settings') {
      problems.experimentId =
        "1–48 lowercase letters, digits or hyphens, starting and ending with a letter or digit, and not 'settings'.";
    } else if (existingIds.includes(draft.experimentId)) {
      problems.experimentId = 'An experiment with this id already exists.';
    }
  }
  const name = draft.name.trim();
  if (!name) problems.name = 'Give the experiment a name.';
  else if (name.length > MAX_NAME_CHARS) problems.name = `At most ${MAX_NAME_CHARS} characters.`;
  if (draft.notes.length > MAX_NOTES_CHARS)
    problems.notes = `At most ${MAX_NOTES_CHARS} characters.`;
  if (!draft.sourceModel.trim())
    problems.sourceModel = 'Choose the model whose requests are copied.';
  if (!draft.targetModel.trim()) problems.targetModel = 'Choose where the shadows go.';
  const sameModel = draft.targetModel.trim() === draft.sourceModel.trim();
  if (draft.targetMode === 'router' && sameModel && draft.targetModel.trim()) {
    problems.targetModel = 'A router target must be another model than the source.';
  }
  // A prompt variant may take a weighted pick among the source's own routes:
  // its shadows' prompts differ from the users', so it is no A/A test.
  if (
    draft.kind === 'engine' &&
    draft.targetMode === 'route' &&
    sameModel &&
    !draft.targetRouteId &&
    draft.targetModel.trim()
  ) {
    problems.targetRouteId = 'On the source model, choose the route to send shadows to.';
  }
  const systemEdit = promptEdit(draft.systemText, draft.systemAt);
  const userEdit = promptEdit(draft.userText, draft.userAt);
  if (draft.kind === 'prompt') {
    const tooLong = `At most ${MAX_PROMPT_EDIT_CHARS.toLocaleString('en-US')} characters.`;
    if (promptEditChars(draft.systemText) > MAX_PROMPT_EDIT_CHARS) problems.systemText = tooLong;
    if (promptEditChars(draft.userText) > MAX_PROMPT_EDIT_CHARS) problems.userText = tooLong;
    if (!systemEdit && !userEdit) {
      problems.userText = 'Add text to the system prompt, the user message or both.';
    }
  }
  if (draft.surfaces.length === 0) problems.surfaces = 'Choose at least one API.';
  else if (draft.targetMode === 'router' && draft.surfaces.includes('messages')) {
    problems.surfaces = ROUTER_TAKES_NO_MESSAGES;
  }
  const rate = Number(draft.ratePercent);
  if (!draft.ratePercent.trim() || !Number.isFinite(rate) || rate <= 0 || rate > 100) {
    problems.ratePercent = 'Above 0 and at most 100.';
  }
  if (draft.salt && !SALT_RE.test(draft.salt)) {
    problems.salt = '1–64 letters, digits, underscores or hyphens.';
  }
  if (draft.includeRoles.some((role) => draft.excludeRoles.includes(role))) {
    problems.excludeRoles = 'A role cannot be both included and excluded.';
  }
  const maxPromptChars = wholeOrNull(draft.maxPromptChars, 1, MAX_PROMPT_CHARS_LIMIT);
  if (maxPromptChars === 'invalid') {
    problems.maxPromptChars = `A whole number from 1 to ${MAX_PROMPT_CHARS_LIMIT.toLocaleString('en-US')}, or empty for no limit.`;
  }
  const maxInFlight = wholeOrNull(draft.maxInFlight, 1, limits.max_in_flight);
  if (maxInFlight === null || maxInFlight === 'invalid') {
    problems.maxInFlight = `A whole number from 1 to ${limits.max_in_flight}.`;
  }
  const dailyBudget = numberOrNull(draft.dailyBudgetUsd, 0, DAILY_BUDGET_MAX);
  if (dailyBudget === 'invalid') {
    problems.dailyBudgetUsd = `From 0 to ${DAILY_BUDGET_MAX.toLocaleString('en-US')}, or empty for no cap.`;
  }
  const dailyRequests = wholeOrNull(draft.dailyRequests, 1, DAILY_REQUESTS_MAX);
  if (dailyRequests === 'invalid') {
    problems.dailyRequests = `A whole number from 1 to ${DAILY_REQUESTS_MAX.toLocaleString('en-US')}, or empty for no cap.`;
  }
  const timeout = numberOrNull(draft.timeoutS, MIN_TIMEOUT_S, limits.max_timeout_s);
  if (timeout === null || timeout === 'invalid') {
    problems.timeoutS = `From ${MIN_TIMEOUT_S} to ${limits.max_timeout_s} seconds.`;
  }
  const keptExpiry =
    storedExpiresAt !== null && draft.expiresAt === toLocalInput(storedExpiresAt)
      ? storedExpiresAt
      : null;
  const expiresAt = keptExpiry !== null ? new Date(keptExpiry) : fromLocalInput(draft.expiresAt);
  if (!expiresAt) {
    problems.expiresAt = 'Choose when the experiment stops.';
  } else if (draft.running) {
    if (expiresAt.getTime() <= now) {
      problems.expiresAt = 'A running experiment needs an expiry in the future.';
    } else if (expiresAt.getTime() > now + limits.max_expiry_days * 86_400_000) {
      problems.expiresAt = `An experiment runs for at most ${limits.max_expiry_days} days.`;
    }
  }
  const payload: SaveExperimentPayload = {
    expected_version: creating ? null : expectedVersion,
    name,
    notes: draft.notes,
    source_model: draft.sourceModel.trim(),
    variant: {
      kind: draft.kind,
      target: {
        mode: draft.targetMode,
        model: draft.targetModel.trim(),
        route_id: draft.targetMode === 'route' && draft.targetRouteId ? draft.targetRouteId : null,
      },
      ...(draft.kind === 'prompt' ? { system: systemEdit, user: userEdit } : {}),
    },
    rate: Number.isFinite(rate) ? Number((rate / 100).toPrecision(12)) : 0,
    sample_by: draft.sampleBy,
    salt: draft.salt || null,
    filters: {
      include_roles: draft.includeRoles,
      exclude_roles: draft.excludeRoles,
      exclude_users: ids(draft.excludeUsers),
      exclude_projects: ids(draft.excludeProjects),
      exclude_organizations: ids(draft.excludeOrganizations),
      research_consent_only: draft.researchConsentOnly,
      stream: draft.stream,
      source: draft.source,
      max_prompt_chars: typeof maxPromptChars === 'number' ? maxPromptChars : null,
      // Any API this release does not know stays as stored.
      surfaces: orderedSurfaces(draft.surfaces) as ExperimentSurface[],
    },
    caps: {
      max_in_flight: typeof maxInFlight === 'number' ? maxInFlight : 1,
      daily_budget_usd: typeof dailyBudget === 'number' ? dailyBudget : null,
      daily_requests: typeof dailyRequests === 'number' ? dailyRequests : null,
      timeout_s: typeof timeout === 'number' ? timeout : MIN_TIMEOUT_S,
    },
    priority: draft.priority,
    store_text: draft.storeText,
    state: draft.running ? 'running' : 'stopped',
    expires_at: keptExpiry ?? (expiresAt ? expiresAt.toISOString() : null),
    allow_shared_capacity: draft.allowSharedCapacity,
  };
  return { payload, problems };
}

/** A route as the target picker names it, with what an administrator should know about it. */
export function routeOptionLabel(route: ProviderRoute): string {
  const notes: string[] = [route.provider];
  if (route.provider === 'staging' || route.upstream_provider === 'staging') notes.push('staging');
  notes.push(
    route.effective_weight > 0
      ? `weight ${formatNumber(route.effective_weight)}, serves users`
      : 'weight 0',
  );
  if (route.disabled) notes.push('disabled');
  return `${route.route_id} (${notes.join(', ')})`;
}

/**
 * A route of a router target that has the endpoint id of a route of a model
 * users reach, and that model. Routing keeps health, claims and circuit alerts
 * by endpoint id, so the gateway refuses such a target; this names the clash
 * before the save. A model users reach is one any role but `admin` may use, or
 * one reserved for an application.
 */
export function sharedEndpoint(
  targetModel: string,
  routes: readonly ProviderRoute[],
  visibility: readonly AdminModelVisibilityItem[],
): { route: ProviderRoute; userModel: string } | null {
  const userModels = new Set(
    visibility
      .filter((item) => item.effective_required_role !== 'admin' || item.reserved_for.length > 0)
      .map((item) => item.model_id),
  );
  const userEndpoints = new Map<string, string>();
  for (const route of routes) {
    if (route.model_id !== targetModel && userModels.has(route.model_id)) {
      userEndpoints.set(route.endpoint_id, route.model_id);
    }
  }
  for (const route of routes) {
    if (route.model_id !== targetModel) continue;
    const userModel = userEndpoints.get(route.endpoint_id);
    if (userModel !== undefined) return { route, userModel };
  }
  return null;
}

function Field({
  label,
  hint,
  problem,
  children,
  htmlFor,
}: {
  label: string;
  hint?: ReactNode;
  problem?: string;
  children: ReactNode;
  htmlFor: string;
}) {
  return (
    <div>
      <label htmlFor={htmlFor} className={FORM_LABEL}>
        {label}
      </label>
      {children}
      {problem ? (
        <p className="mt-1 text-[11px] text-red-600" id={`${htmlFor}-problem`}>
          {problem}
        </p>
      ) : hint ? (
        <p className={FIELD_HINT}>{hint}</p>
      ) : null}
    </div>
  );
}

function Fieldset({ legend, children }: { legend: string; children: ReactNode }) {
  return (
    <fieldset className="space-y-3 rounded-lg border border-gray-200 p-4">
      <legend className="px-1 text-[12px] font-semibold text-gray-900">{legend}</legend>
      {children}
    </fieldset>
  );
}

/**
 * Create or edit one experiment, in a dialog over the Experiments tab.
 *
 * The draft is kept until it is saved or the dialog is closed: a refusal shows
 * the gateway's reason above the buttons, and a save that lost a race to
 * another administrator's (409) keeps every field as typed, says what changed,
 * and offers to load the stored experiment instead.
 */
export function ExperimentEditor({
  initial,
  startRunning,
  limits,
  globalMaxInFlight,
  routes,
  routesError,
  visibility,
  existingIds,
  busy,
  confirmOpen,
  onSubmit,
  onClose,
}: {
  initial: Experiment | null;
  /** Open with the experiment set to run (Start on an expired experiment). */
  startRunning: boolean;
  limits: ExperimentLimits;
  /** Shadows one process runs at once over every experiment, which caps this one too. */
  globalMaxInFlight: number;
  routes: ProviderRoute[];
  routesError: string | null;
  visibility: AdminModelVisibilityItem[];
  existingIds: readonly string[];
  busy: boolean;
  /** Whether a confirmation is open over the editor; it takes Escape then. */
  confirmOpen: boolean;
  onSubmit: (
    experimentId: string,
    payload: SaveExperimentPayload,
    hooks: ExperimentSaveHooks,
  ) => Promise<string | null>;
  onClose: () => void;
}) {
  const creating = initial === null;
  const [draft, setDraft] = useState<ExperimentDraft>(() =>
    draftFrom(initial, limits, startRunning),
  );
  const [expectedVersion, setExpectedVersion] = useState<number | null>(initial?.version ?? null);
  // The stored experiment the draft was loaded from: the one opened, or the one
  // loaded after a conflict.
  const [base, setBase] = useState<Experiment | null>(initial);
  const [submitted, setSubmitted] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // Set when a save met a stored experiment that changed (or went) since it was read.
  const [conflict, setConflict] = useState<{ latest: Experiment | null } | null>(null);
  const idPrefix = useId();
  const titleId = `${idPrefix}-title`;
  const firstFieldRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    firstFieldRef.current?.focus();
  }, []);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      // A confirmation open over the editor takes Escape itself.
      if (event.key === 'Escape' && !busy && !confirmOpen) onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [busy, confirmOpen, onClose]);

  const set = <K extends keyof ExperimentDraft>(key: K, value: ExperimentDraft[K]) =>
    setDraft((current) => ({ ...current, [key]: value }));

  const liveRoutes = useMemo(() => routes.filter((route) => !route.removed), [routes]);
  const models = useMemo(() => {
    const all = new Set<string>(liveRoutes.map((route) => route.model_id));
    for (const item of visibility) all.add(item.model_id);
    return Array.from(all).sort();
  }, [liveRoutes, visibility]);
  const requiredRole = useMemo(
    () => new Map(visibility.map((item) => [item.model_id, item.effective_required_role])),
    [visibility],
  );
  const reservedFor = useMemo(
    () => new Map(visibility.map((item) => [item.model_id, item.reserved_for])),
    [visibility],
  );
  const targetRoutes = useMemo(
    () =>
      liveRoutes
        .filter((route) => route.model_id === draft.targetModel)
        .sort((a, b) => a.route_id.localeCompare(b.route_id)),
    [liveRoutes, draft.targetModel],
  );
  const chosenRoute = targetRoutes.find((route) => route.route_id === draft.targetRouteId);
  const pickers = routesError === null && models.length > 0;

  const { payload, problems } = buildPayload(draft, {
    creating,
    expectedVersion,
    limits,
    existingIds,
    storedExpiresAt: base?.expires_at ?? null,
  });
  const shown: Problems = submitted ? problems : {};
  // The cap the draft asks for, when it is above what all experiments may run together.
  const ownMaxInFlight = draft.allowSharedCapacity
    ? Math.min(payload.caps.max_in_flight, limits.shared_capacity_max_in_flight)
    : payload.caps.max_in_flight;
  const aboveGlobalCap = problems.maxInFlight === undefined && ownMaxInFlight > globalMaxInFlight;
  const sameModel = draft.targetModel === draft.sourceModel && draft.targetModel !== '';
  const targetRole = requiredRole.get(draft.targetModel);
  const targetReserved = reservedFor.get(draft.targetModel) ?? [];
  const clash = useMemo(
    () =>
      draft.targetMode === 'router' && draft.targetModel
        ? sharedEndpoint(draft.targetModel, liveRoutes, visibility)
        : null,
    [draft.targetMode, draft.targetModel, liveRoutes, visibility],
  );
  const known: readonly string[] = EXPERIMENT_SURFACES;
  const unknownSurfaces = draft.surfaces.filter((surface) => !known.includes(surface));
  const servedSurfaces: readonly string[] = surfacesServedBy(draft.targetMode);

  const loadStored = async () => {
    if (!initial) return;
    try {
      const latest = await getExperiment(initial.experiment_id);
      setDraft(draftFrom(latest, limits, false));
      setBase(latest);
      setExpectedVersion(latest.version);
      setConflict(null);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const hooks: ExperimentSaveHooks = {
    onConflict: async () => {
      if (creating || !initial) return;
      try {
        const latest = await getExperiment(initial.experiment_id);
        setConflict({ latest });
        // Saving again replaces that version with this draft, knowingly.
        setExpectedVersion(latest.version);
      } catch (err) {
        if (err instanceof APIError && err.statusCode === 404) {
          setConflict({ latest: null });
          setExpectedVersion(null);
        }
      }
    },
  };

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setSubmitted(true);
    if (Object.keys(problems).length > 0 || busy) return;
    setError(null);
    const experimentId = creating ? draft.experimentId : initial.experiment_id;
    // An experiment that was deleted while edited is created anew from the draft.
    const failure = await onSubmit(experimentId, payload, hooks);
    if (failure) setError(failure);
  };

  const input = (key: keyof ExperimentDraft, extra = '') =>
    `${TEXT_FIELD} ${shown[key] ? FIELD_INVALID : ''} ${extra}`;
  const fieldId = (key: keyof ExperimentDraft) => `${idPrefix}-${key}`;

  return (
    <div className="fixed inset-0 !m-0 z-50 overflow-y-auto bg-gray-900/30 px-4 py-8">
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        className="mx-auto w-full max-w-4xl rounded-lg border border-gray-200 bg-white p-5 shadow-xl"
      >
        <form noValidate onSubmit={(event) => void submit(event)} className="space-y-4">
          <div className="flex items-start justify-between gap-3">
            <div>
              <h3 id={titleId} className="text-[14px] font-semibold text-gray-900">
                {creating ? 'New experiment' : `Edit experiment ${initial.experiment_id}`}
              </h3>
              <p className="mt-0.5 text-[12px] text-gray-500">
                Starting an experiment, or making it run more shadows or send them elsewhere, asks
                you to confirm.
              </p>
            </div>
            <button
              type="button"
              className="-mr-1 rounded px-1.5 text-[18px] font-semibold leading-none text-gray-500 transition hover:text-gray-900 disabled:opacity-50"
              onClick={onClose}
              disabled={busy}
              aria-label="Close"
            >
              &times;
            </button>
          </div>

          {conflict ? (
            <AdminNotice
              tone="warning"
              role="status"
              action={
                conflict.latest ? (
                  <button type="button" className={NOTICE_ACTION} onClick={() => void loadStored()}>
                    Load the stored experiment
                  </button>
                ) : null
              }
            >
              {conflict.latest ? (
                <>
                  Another save changed this experiment since you opened it (now version{' '}
                  {conflict.latest.version}
                  {conflict.latest.updated_by ? `, by ${conflict.latest.updated_by}` : ''}). Your
                  changes are kept below: save again to replace that version with them, or load the
                  stored experiment to start from it.
                </>
              ) : (
                <>
                  This experiment was deleted since you opened it. Save again to create it from your
                  changes.
                </>
              )}
            </AdminNotice>
          ) : null}
          {routesError ? (
            <AdminNotice tone="warning">
              The routes could not be loaded ({routesError}), so models and routes are typed by id.
            </AdminNotice>
          ) : null}

          <Fieldset legend="Experiment">
            <div className="grid gap-3 sm:grid-cols-2">
              <Field
                label="Experiment id"
                htmlFor={fieldId('experimentId')}
                problem={shown.experimentId}
                hint={
                  creating
                    ? 'Lowercase letters, digits and hyphens. It cannot be changed later.'
                    : undefined
                }
              >
                <input
                  id={fieldId('experimentId')}
                  ref={creating ? firstFieldRef : undefined}
                  className={input('experimentId', 'font-mono')}
                  value={draft.experimentId}
                  onChange={(event) => set('experimentId', event.target.value.trim().toLowerCase())}
                  disabled={!creating || busy}
                  autoComplete="off"
                  spellCheck={false}
                />
              </Field>
              <Field label="Name" htmlFor={fieldId('name')} problem={shown.name}>
                <input
                  id={fieldId('name')}
                  ref={creating ? undefined : firstFieldRef}
                  className={input('name')}
                  value={draft.name}
                  onChange={(event) => set('name', event.target.value)}
                  disabled={busy}
                  maxLength={MAX_NAME_CHARS}
                />
              </Field>
            </div>
            <Field label="Notes" htmlFor={fieldId('notes')} problem={shown.notes}>
              <textarea
                id={fieldId('notes')}
                className={input('notes')}
                rows={2}
                value={draft.notes}
                onChange={(event) => set('notes', event.target.value)}
                disabled={busy}
              />
            </Field>
          </Fieldset>

          <Fieldset legend="What is copied, and what its shadow changes">
            <div className="grid gap-3 sm:grid-cols-2">
              <Field
                label="Source model"
                htmlFor={fieldId('sourceModel')}
                problem={shown.sourceModel}
                hint="Its requests are sampled; users keep getting its answers."
              >
                {pickers ? (
                  <Select
                    id={fieldId('sourceModel')}
                    className="w-full"
                    value={draft.sourceModel}
                    onValueChange={(value) => set('sourceModel', value)}
                    options={modelOptions(models, draft.sourceModel)}
                    placeholder="Choose a model…"
                    aria-invalid={Boolean(shown.sourceModel)}
                    disabled={busy}
                  />
                ) : (
                  <input
                    id={fieldId('sourceModel')}
                    className={input('sourceModel', 'font-mono')}
                    value={draft.sourceModel}
                    onChange={(event) => set('sourceModel', event.target.value)}
                    disabled={busy}
                  />
                )}
              </Field>
              <Field label="Kind" htmlFor={fieldId('kind')} hint={KIND_HINTS[draft.kind]}>
                <Select<ExperimentDraft['kind']>
                  id={fieldId('kind')}
                  className="w-full"
                  value={draft.kind}
                  onValueChange={(value) => set('kind', value)}
                  options={KIND_OPTIONS}
                  disabled={busy}
                />
              </Field>
              <Field label="Shadows go to" htmlFor={fieldId('targetMode')}>
                <Select<ExperimentDraft['targetMode']>
                  id={fieldId('targetMode')}
                  className="w-full"
                  value={draft.targetMode}
                  onValueChange={(value) =>
                    setDraft((current) => ({
                      ...current,
                      targetMode: value,
                      targetRouteId: '',
                      surfaces: surfacesForMode(current.surfaces, current.targetMode, value),
                    }))
                  }
                  options={TARGET_MODE_OPTIONS}
                  disabled={busy}
                />
              </Field>
              <Field
                label="Target model"
                htmlFor={fieldId('targetModel')}
                problem={shown.targetModel}
                hint={
                  draft.targetMode === 'router'
                    ? 'Its own router picks among its routes and learns from the shadows, so it must be a model only administrators may use, with endpoint ids of its own.'
                    : draft.kind === 'prompt'
                      ? 'The source model, to compare on its own routes, or another model.'
                      : 'The source model, to try another of its routes, or another model.'
                }
              >
                {pickers ? (
                  <Select
                    id={fieldId('targetModel')}
                    className="w-full"
                    value={draft.targetModel}
                    onValueChange={(value) =>
                      setDraft((current) => ({ ...current, targetModel: value, targetRouteId: '' }))
                    }
                    options={modelOptions(models, draft.targetModel, (model) => {
                      const role = requiredRole.get(model);
                      return draft.targetMode === 'router' && role && role !== 'admin'
                        ? 'users may use it'
                        : undefined;
                    })}
                    placeholder="Choose a model…"
                    aria-invalid={Boolean(shown.targetModel)}
                    disabled={busy}
                  />
                ) : (
                  <input
                    id={fieldId('targetModel')}
                    className={input('targetModel', 'font-mono')}
                    value={draft.targetModel}
                    onChange={(event) => set('targetModel', event.target.value)}
                    disabled={busy}
                  />
                )}
              </Field>
              {draft.targetMode === 'route' ? (
                <Field
                  label="Target route"
                  htmlFor={fieldId('targetRouteId')}
                  problem={shown.targetRouteId}
                  hint="Weight-0 and staging routes are offered: shadows reach a route whatever its weight."
                >
                  {pickers ? (
                    <Select
                      id={fieldId('targetRouteId')}
                      className="w-full"
                      value={draft.targetRouteId}
                      onValueChange={(value) => set('targetRouteId', value)}
                      options={[
                        // Only another model, or a prompt variant, may take a
                        // weighted pick; on the source model an engine
                        // variant must name one route.
                        ...(sameModel && draft.kind === 'engine'
                          ? []
                          : [{ value: '', label: 'Weighted pick among its live routes' }]),
                        ...(draft.targetRouteId && !chosenRoute
                          ? [
                              {
                                value: draft.targetRouteId,
                                label: `${draft.targetRouteId} (not found)`,
                              },
                            ]
                          : []),
                        ...targetRoutes.map((route) => ({
                          value: route.route_id,
                          label: routeOptionLabel(route),
                        })),
                      ]}
                      placeholder={draft.targetModel ? 'Choose a route…' : 'Choose the model first'}
                      aria-invalid={Boolean(shown.targetRouteId)}
                      disabled={busy || !draft.targetModel}
                    />
                  ) : (
                    <input
                      id={fieldId('targetRouteId')}
                      className={input('targetRouteId', 'font-mono')}
                      value={draft.targetRouteId}
                      onChange={(event) => set('targetRouteId', event.target.value)}
                      placeholder={
                        sameModel && draft.kind === 'engine'
                          ? ''
                          : 'Empty: weighted pick among its live routes'
                      }
                      disabled={busy}
                    />
                  )}
                </Field>
              ) : null}
            </div>
            {chosenRoute?.disabled ? (
              <AdminNotice tone="warning">
                This route is disabled. A running experiment cannot send shadows to it: enable the
                route, or save the experiment stopped.
              </AdminNotice>
            ) : null}
            {draft.kind === 'prompt' &&
            draft.targetMode === 'route' &&
            sameModel &&
            !draft.targetRouteId &&
            !draft.allowSharedCapacity ? (
              <AdminNotice tone="warning">
                A weighted pick among {draft.targetModel}&apos;s live routes sends shadows where
                users&apos; requests go, so they would compete with them. A running experiment is
                refused unless it allows shared capacity (below).
              </AdminNotice>
            ) : null}
            {chosenRoute && chosenRoute.effective_weight > 0 && !draft.allowSharedCapacity ? (
              <AdminNotice tone="warning">
                This route takes users&apos; traffic, so shadows would compete with their requests.
                A running experiment is refused unless it allows shared capacity (below).
              </AdminNotice>
            ) : null}
            {draft.targetMode === 'router' && targetRole && targetRole !== 'admin' ? (
              <AdminNotice tone="warning">
                Users may use {draft.targetModel}. A router target must be a model only
                administrators may use; a running experiment is refused.
              </AdminNotice>
            ) : null}
            {clash ? (
              <AdminNotice tone="warning">
                {draft.targetModel}&apos;s route {clash.route.route_id} has the endpoint id{' '}
                <span className="font-mono">{clash.route.endpoint_id}</span>, which a route of{' '}
                {clash.userModel} also has, and users reach {clash.userModel}. Routing keeps health,
                claims and circuit alerts by endpoint id, so a running experiment is refused: give
                the route an endpoint id of its own.
              </AdminNotice>
            ) : null}
            {draft.targetMode === 'router' && targetReserved.length > 0 ? (
              <AdminNotice tone="warning">
                {draft.targetModel} is reserved for {targetReserved.join(', ')}, whose users reach
                it whatever role it requires, so it is never a router target.
              </AdminNotice>
            ) : null}
          </Fieldset>

          {draft.kind === 'prompt' ? (
            <Fieldset legend="The change to the shadow's prompt">
              <p className={FIELD_HINT}>
                The text is added as written: joined to what is there by a blank line, or as a part
                of its own where the content is made of parts. Only the shadow&apos;s prompt
                changes. A request with no place for the change, such as one without a user message,
                is declined rather than run without it.
              </p>
              <div className="grid gap-3 sm:grid-cols-[1fr_11rem]">
                <Field
                  label="Add to the system prompt"
                  htmlFor={fieldId('systemText')}
                  problem={shown.systemText}
                  hint="Empty adds nothing. A request without a system prompt gets one."
                >
                  <textarea
                    id={fieldId('systemText')}
                    className={input('systemText')}
                    rows={3}
                    value={draft.systemText}
                    onChange={(event) => set('systemText', event.target.value)}
                    aria-invalid={Boolean(shown.systemText)}
                    disabled={busy}
                  />
                </Field>
                <Field label="Where in the system prompt" htmlFor={fieldId('systemAt')}>
                  <Select<ExperimentPromptEdit['at']>
                    id={fieldId('systemAt')}
                    className="w-full"
                    value={draft.systemAt}
                    onValueChange={(value) => set('systemAt', value)}
                    options={PLACE_OPTIONS}
                    disabled={busy}
                  />
                </Field>
                <Field
                  label="Add to the last user message"
                  htmlFor={fieldId('userText')}
                  problem={shown.userText}
                  hint='Empty adds nothing. For example "Be concise." at the end.'
                >
                  <textarea
                    id={fieldId('userText')}
                    className={input('userText')}
                    rows={3}
                    value={draft.userText}
                    onChange={(event) => set('userText', event.target.value)}
                    aria-invalid={Boolean(shown.userText)}
                    disabled={busy}
                  />
                </Field>
                <Field label="Where in the user message" htmlFor={fieldId('userAt')}>
                  <Select<ExperimentPromptEdit['at']>
                    id={fieldId('userAt')}
                    className="w-full"
                    value={draft.userAt}
                    onValueChange={(value) => set('userAt', value)}
                    options={PLACE_OPTIONS}
                    disabled={busy}
                  />
                </Field>
              </div>
            </Fieldset>
          ) : null}

          <Fieldset legend="Sampling">
            <div className="grid gap-3 sm:grid-cols-3">
              <Field
                label="Share sampled (%)"
                htmlFor={fieldId('ratePercent')}
                problem={shown.ratePercent}
                hint="Lowering it later keeps a subset of the samples."
              >
                <input
                  id={fieldId('ratePercent')}
                  className={input('ratePercent')}
                  inputMode="decimal"
                  value={draft.ratePercent}
                  onChange={(event) => set('ratePercent', event.target.value)}
                  disabled={busy}
                />
              </Field>
              <Field
                label="A sample is"
                htmlFor={fieldId('sampleBy')}
                hint={SAMPLE_BY_OPTIONS.find((option) => option.value === draft.sampleBy)?.hint}
              >
                <Select<ExperimentSampleBy>
                  id={fieldId('sampleBy')}
                  className="w-full"
                  value={draft.sampleBy}
                  onValueChange={(value) => set('sampleBy', value)}
                  options={SAMPLE_BY_OPTIONS.map(({ value, label }) => ({ value, label }))}
                  disabled={busy}
                />
              </Field>
              <Field
                label="Salt"
                htmlFor={fieldId('salt')}
                problem={shown.salt}
                hint={
                  creating
                    ? "Empty for a new one. Experiments sharing a salt sample the same requests: give another experiment's salt to compare variants on one sample."
                    : `Empty keeps ${base?.salt ?? 'the stored salt'}. Experiments sharing a salt sample the same requests.`
                }
              >
                <input
                  id={fieldId('salt')}
                  className={input('salt', 'font-mono')}
                  value={draft.salt}
                  onChange={(event) => set('salt', event.target.value.trim())}
                  disabled={busy}
                  autoComplete="off"
                  spellCheck={false}
                />
              </Field>
            </div>
          </Fieldset>

          <Fieldset legend="Which requests">
            <div role="group" aria-labelledby={fieldId('surfaces')}>
              <p id={fieldId('surfaces')} className={FORM_LABEL}>
                APIs
              </p>
              <div className="flex flex-wrap gap-x-4 gap-y-1">
                {EXPERIMENT_SURFACES.map((surface) => (
                  <label
                    key={surface}
                    className={`flex items-center gap-1.5 text-[12px] ${
                      servedSurfaces.includes(surface) ? 'text-gray-700' : 'text-gray-400'
                    }`}
                    title={
                      servedSurfaces.includes(surface)
                        ? SURFACE_PATHS[surface]
                        : ROUTER_TAKES_NO_MESSAGES
                    }
                  >
                    <input
                      type="checkbox"
                      className={CHECKBOX}
                      checked={draft.surfaces.includes(surface)}
                      disabled={busy || !servedSurfaces.includes(surface)}
                      onChange={(event) =>
                        set(
                          'surfaces',
                          event.target.checked
                            ? [...draft.surfaces, surface]
                            : draft.surfaces.filter((value) => value !== surface),
                        )
                      }
                    />
                    {SURFACE_LABELS[surface]}
                    <span className="font-mono text-[11px] text-gray-400">
                      {SURFACE_PATHS[surface]}
                    </span>
                  </label>
                ))}
              </div>
              {shown.surfaces ? (
                <p className="mt-1 text-[11px] text-red-600">{shown.surfaces}</p>
              ) : (
                <p className={FIELD_HINT}>
                  Requests to the APIs checked are sampled.
                  {draft.targetMode === 'router' ? ` ${ROUTER_TAKES_NO_MESSAGES}` : ''}
                  {unknownSurfaces.length > 0
                    ? ` Also ${unknownSurfaces.join(', ')}, which this console does not know; saving keeps them.`
                    : ''}
                </p>
              )}
            </div>
            <div className="grid gap-3 sm:grid-cols-2">
              <div>
                <p className={FORM_LABEL}>Only these roles</p>
                <div className="flex flex-wrap gap-3">
                  {ROLES.map((role) => (
                    <label
                      key={role.value}
                      className="flex items-center gap-1.5 text-[12px] text-gray-700"
                    >
                      <input
                        type="checkbox"
                        className={CHECKBOX}
                        checked={draft.includeRoles.includes(role.value)}
                        disabled={busy || draft.excludeRoles.includes(role.value)}
                        onChange={(event) =>
                          set(
                            'includeRoles',
                            event.target.checked
                              ? [...draft.includeRoles, role.value]
                              : draft.includeRoles.filter((value) => value !== role.value),
                          )
                        }
                      />
                      {role.label}
                    </label>
                  ))}
                </div>
                <p className={FIELD_HINT}>None checked: every role.</p>
              </div>
              <div>
                <p className={FORM_LABEL}>Never these roles</p>
                <div className="flex flex-wrap gap-3">
                  {ROLES.map((role) => (
                    <label
                      key={role.value}
                      className="flex items-center gap-1.5 text-[12px] text-gray-700"
                    >
                      <input
                        type="checkbox"
                        className={CHECKBOX}
                        checked={draft.excludeRoles.includes(role.value)}
                        disabled={busy || draft.includeRoles.includes(role.value)}
                        onChange={(event) =>
                          set(
                            'excludeRoles',
                            event.target.checked
                              ? [...draft.excludeRoles, role.value]
                              : draft.excludeRoles.filter((value) => value !== role.value),
                          )
                        }
                      />
                      {role.label}
                    </label>
                  ))}
                </div>
                {shown.excludeRoles ? (
                  <p className="mt-1 text-[11px] text-red-600">{shown.excludeRoles}</p>
                ) : null}
              </div>
              <Field
                label="Never these users"
                htmlFor={fieldId('excludeUsers')}
                hint="User ids, one per line."
              >
                <textarea
                  id={fieldId('excludeUsers')}
                  className={input('excludeUsers', 'font-mono')}
                  rows={2}
                  value={draft.excludeUsers}
                  onChange={(event) => set('excludeUsers', event.target.value)}
                  disabled={busy}
                />
              </Field>
              <Field
                label="Never these projects"
                htmlFor={fieldId('excludeProjects')}
                hint="Project ids, one per line."
              >
                <textarea
                  id={fieldId('excludeProjects')}
                  className={input('excludeProjects', 'font-mono')}
                  rows={2}
                  value={draft.excludeProjects}
                  onChange={(event) => set('excludeProjects', event.target.value)}
                  disabled={busy}
                />
              </Field>
              <Field
                label="Never these organizations"
                htmlFor={fieldId('excludeOrganizations')}
                hint="Organization ids, one per line."
              >
                <textarea
                  id={fieldId('excludeOrganizations')}
                  className={input('excludeOrganizations', 'font-mono')}
                  rows={2}
                  value={draft.excludeOrganizations}
                  onChange={(event) => set('excludeOrganizations', event.target.value)}
                  disabled={busy}
                />
              </Field>
              <div className="grid grid-cols-2 gap-3">
                <Field label="Streaming" htmlFor={fieldId('stream')}>
                  <Select<ExperimentStreamFilter>
                    id={fieldId('stream')}
                    className="w-full"
                    value={draft.stream}
                    onValueChange={(value) => set('stream', value)}
                    options={STREAM_OPTIONS}
                    disabled={busy}
                  />
                </Field>
                <Field label="Requests from" htmlFor={fieldId('source')}>
                  <Select<ExperimentSourceFilter>
                    id={fieldId('source')}
                    className="w-full"
                    value={draft.source}
                    onValueChange={(value) => set('source', value)}
                    options={SOURCE_OPTIONS}
                    disabled={busy}
                  />
                </Field>
                <Field
                  label="Longest prompt (chars)"
                  htmlFor={fieldId('maxPromptChars')}
                  problem={shown.maxPromptChars}
                  hint="Empty for no limit."
                >
                  <input
                    id={fieldId('maxPromptChars')}
                    className={input('maxPromptChars')}
                    inputMode="numeric"
                    value={draft.maxPromptChars}
                    onChange={(event) => set('maxPromptChars', event.target.value)}
                    disabled={busy}
                  />
                </Field>
              </div>
            </div>
            <label className="flex items-start gap-2 text-[12px] text-gray-700">
              <input
                type="checkbox"
                className={`${CHECKBOX} mt-0.5`}
                checked={draft.researchConsentOnly}
                onChange={(event) => set('researchConsentOnly', event.target.checked)}
                disabled={busy}
              />
              <span>Only requests made after their user consented to research use</span>
            </label>
          </Fieldset>

          <Fieldset legend="Caps">
            <p className="text-[12px] text-gray-600">
              Caps on shadows at once apply to each gateway process: with N processes, up to N times
              as many shadows run at once. The daily caps count every process&apos;s shadows since
              00:00 UTC, read once a minute. A full cap skips a sample rather than queueing it.
            </p>
            <div className="grid gap-3 sm:grid-cols-4">
              <Field
                label="Shadows at once"
                htmlFor={fieldId('maxInFlight')}
                problem={shown.maxInFlight}
                hint={
                  draft.allowSharedCapacity
                    ? `Per process; at most ${limits.shared_capacity_max_in_flight} with shared capacity, and ${globalMaxInFlight} over all experiments.`
                    : `Per process; at most ${globalMaxInFlight} over all experiments.`
                }
              >
                <input
                  id={fieldId('maxInFlight')}
                  className={input('maxInFlight')}
                  inputMode="numeric"
                  value={draft.maxInFlight}
                  onChange={(event) => set('maxInFlight', event.target.value)}
                  disabled={busy}
                />
              </Field>
              <Field
                label="Daily budget (USD)"
                htmlFor={fieldId('dailyBudgetUsd')}
                problem={shown.dailyBudgetUsd}
                hint="At the target's price; empty for no cap."
              >
                <input
                  id={fieldId('dailyBudgetUsd')}
                  className={input('dailyBudgetUsd')}
                  inputMode="decimal"
                  value={draft.dailyBudgetUsd}
                  onChange={(event) => set('dailyBudgetUsd', event.target.value)}
                  disabled={busy}
                />
              </Field>
              <Field
                label="Daily shadows"
                htmlFor={fieldId('dailyRequests')}
                problem={shown.dailyRequests}
                hint="Empty for no cap."
              >
                <input
                  id={fieldId('dailyRequests')}
                  className={input('dailyRequests')}
                  inputMode="numeric"
                  value={draft.dailyRequests}
                  onChange={(event) => set('dailyRequests', event.target.value)}
                  disabled={busy}
                />
              </Field>
              <Field
                label="Timeout (s)"
                htmlFor={fieldId('timeoutS')}
                problem={shown.timeoutS}
                hint="A longer shadow is ended and recorded as a timeout."
              >
                <input
                  id={fieldId('timeoutS')}
                  className={input('timeoutS')}
                  inputMode="decimal"
                  value={draft.timeoutS}
                  onChange={(event) => set('timeoutS', event.target.value)}
                  disabled={busy}
                />
              </Field>
            </div>
            {aboveGlobalCap ? (
              <AdminNotice tone="warning">
                All experiments together run at most {globalMaxInFlight} shadows at once per
                process, so this one never reaches {ownMaxInFlight}. To allow more, raise
                &ldquo;Shadows at once, per process&rdquo; under All experiments.
              </AdminNotice>
            ) : null}
          </Fieldset>

          <Fieldset legend="Running">
            <div className="grid gap-3 sm:grid-cols-2">
              <Field
                label="Upstream priority"
                htmlFor={fieldId('priority')}
                hint={
                  draft.priority === 'lowest'
                    ? "Shadows wait behind users' requests where the upstream schedules by priority, so their latency can read worse than production's."
                    : "Shadows go at the user's own priority, for a like-for-like latency comparison."
                }
              >
                <Select<ExperimentDraft['priority']>
                  id={fieldId('priority')}
                  className="w-full"
                  value={draft.priority}
                  onValueChange={(value) => set('priority', value)}
                  options={PRIORITY_OPTIONS}
                  disabled={busy}
                />
              </Field>
              <Field
                label="Stops at"
                htmlFor={fieldId('expiresAt')}
                problem={shown.expiresAt}
                hint={`Your local time; at most ${limits.max_expiry_days} days ahead for a running experiment.`}
              >
                <input
                  id={fieldId('expiresAt')}
                  type="datetime-local"
                  className={input('expiresAt')}
                  value={draft.expiresAt}
                  onChange={(event) => set('expiresAt', event.target.value)}
                  disabled={busy}
                />
              </Field>
            </div>
            <label className="flex items-start gap-2 text-[12px] text-gray-700">
              <input
                type="checkbox"
                className={`${CHECKBOX} mt-0.5`}
                checked={draft.storeText}
                onChange={(event) => set('storeText', event.target.checked)}
                disabled={busy}
              />
              <span>
                Keep the prompt and both answers
                <span className="block text-[11px] text-gray-500">
                  {limits.text_storage_available
                    ? 'Not for declined samples. Kept with the results until the retention deletes them, and removed with an account.'
                    : 'This deployment does not store full content, so only lengths and hashes are kept.'}
                </span>
              </span>
            </label>
            <label className="flex items-start gap-2 text-[12px] text-gray-700">
              <input
                type="checkbox"
                className={`${CHECKBOX} mt-0.5`}
                checked={draft.allowSharedCapacity}
                onChange={(event) => set('allowSharedCapacity', event.target.checked)}
                disabled={busy}
              />
              <span>
                Allow a target that shares capacity with users&apos; requests
                <span className="block text-[11px] text-gray-500">
                  A target that takes users&apos; traffic, or uses a provider key or engine that
                  does, competes with them for every shadow. Shadows are then capped at{' '}
                  {limits.shared_capacity_max_in_flight} at once per process.
                </span>
              </span>
            </label>
            <label className="flex items-start gap-2 text-[12px] font-medium text-gray-900">
              <input
                type="checkbox"
                className={`${CHECKBOX} mt-0.5`}
                checked={draft.running}
                onChange={(event) => set('running', event.target.checked)}
                disabled={busy}
              />
              <span>
                Run the experiment: copy requests once saved
                <span className="block text-[11px] font-normal text-gray-500">
                  Unchecked, the experiment is saved stopped and runs nothing in shadow.
                </span>
              </span>
            </label>
          </Fieldset>

          {error ? (
            <AdminNotice role="alert" onDismiss={() => setError(null)}>
              {error}
            </AdminNotice>
          ) : null}
          {submitted && Object.keys(problems).length > 0 ? (
            <p className="text-[12px] text-red-600" role="alert">
              Fix the fields marked above to save.
            </p>
          ) : null}

          <div className="flex justify-end gap-2">
            <button type="button" className={BUTTON_SECONDARY} onClick={onClose} disabled={busy}>
              Cancel
            </button>
            <button type="submit" className={BUTTON_PRIMARY} disabled={busy}>
              {busy ? 'Saving…' : draft.running ? 'Save and run' : 'Save stopped'}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
