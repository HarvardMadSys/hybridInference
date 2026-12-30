'use client';

import Link from 'next/link';
import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react';
import toast from 'react-hot-toast';

import {
  AdminEmptyState,
  AdminLoading,
  AdminNotice,
  AdminSection,
} from '@/components/features/admin/AdminPrimitives';
import {
  BUTTON_PRIMARY,
  BUTTON_SECONDARY,
  CONTROL,
  FIELD_HINT,
  FORM_LABEL,
  NOTICE_ACTION,
  PANEL,
  PILL,
  ROW_ACTION,
  ROW_ACTION_DANGER,
  TABLE_CELL,
  TABLE_HEAD_CELL,
} from '@/components/features/admin/adminStyles';
import {
  ReauthPassword,
  useConfirmsWithoutPassword,
} from '@/components/features/admin/confirm/ReauthPassword';
import { useSpendAdminSso } from '@/components/features/admin/confirm/adminSsoReauth';
import { useConfirmAction } from '@/components/features/admin/confirm/useConfirmAction';
import { experimentResultsHref } from '@/components/features/admin/experimentRoutes';
import {
  INACTIVE_REASON_LABELS,
  INACTIVE_REASON_TITLES,
  ISOLATION_BREACH_LABELS,
  KIND_LABELS,
  WARNING_TEXT,
  formatCount,
  formatPercent,
  formatUsd,
  formatWhen,
  hasExpired,
  labelOf,
  promptChanges,
  surfacesLabel,
  variantLabel,
  type PromptChange,
} from '@/components/features/admin/experimentText';
import {
  EXPERIMENT_SURFACES,
  deleteExperiment,
  listExperiments,
  listModelVisibility,
  listProviderRoutes,
  saveExperiment,
  stopExperiment,
  updateExperimentSettings,
  type AdminModelVisibilityItem,
  type DeleteExperimentResponse,
  type Experiment,
  type ExperimentSettings,
  type ListExperimentsResponse,
  type ProviderRoute,
  type SaveExperimentPayload,
} from '@/lib/api/admin';
import { APIError, getErrorMessage } from '@/lib/utils/errors';

import { ExperimentEditor, type ExperimentSaveHooks } from './ExperimentEditor';

/**
 * The id prefix of the experiments the research platform proposes.
 * An administrator starts them here, and every save keeps the research policy.
 */
export const RESEARCH_ID_PREFIX = 'oe-';

function researchNote(source?: string | null): string {
  const platform = source ? `the research platform (${source})` : 'the research platform';
  return (
    `Proposed by ${platform}. It takes only the requests of users who ` +
    "consented to research use, keeps no text and shares no capacity with users' requests. " +
    'Every save keeps those rules.'
  );
}

/** The longest stretch of an added text the table shows; the whole text is its title. */
const CHANGE_PREVIEW_CHARS = 80;

function preview(text: string): string {
  const flat = text.replace(/\s+/g, ' ').trim();
  return flat.length > CHANGE_PREVIEW_CHARS ? `${flat.slice(0, CHANGE_PREVIEW_CHARS - 1)}…` : flat;
}

/**
 * What a prompt variant adds to its shadows' prompts, in full, for the start
 * confirmation: whoever starts an experiment reads its text first. A
 * researcher's text gets a note on what an instruction can reveal.
 */
function PromptChangeList({ changes, research }: { changes: PromptChange[]; research: boolean }) {
  if (changes.length === 0) return null;
  return (
    <div className="mt-2 space-y-1">
      <p>Each shadow&apos;s prompt is changed first; the user&apos;s request runs as sent:</p>
      <ul className="list-disc space-y-1 pl-5">
        {changes.map((change) => (
          <li key={change.part}>
            {change.part}, {change.place}:{' '}
            <q className="whitespace-pre-wrap break-words">{change.text}</q>
          </li>
        ))}
      </ul>
      {research ? (
        <p className="text-[12px] text-amber-800">
          The researcher wrote this text. Read it before starting: an instruction can make what the
          target measures depend on what users&apos; prompts say.
        </p>
      ) : null}
    </div>
  );
}

/** The gateway's own sentence: the shared mapping reads any 409 as a sign-up conflict. */
export function experimentErrorMessage(err: unknown): string {
  return err instanceof APIError && err.message ? err.message : getErrorMessage(err);
}

/** Whether the gateway asks the signed-in administrator to confirm the write. */
function asksForConfirmation(err: unknown): boolean {
  return err instanceof APIError && err.code === 'ADMIN_CONFIRMATION_REQUIRED';
}

/** The save that writes `experiment` back as stored, with the changes given. */
export function payloadFromExperiment(
  experiment: Experiment,
  changes: Partial<SaveExperimentPayload> = {},
): SaveExperimentPayload {
  return {
    expected_version: experiment.version,
    name: experiment.name,
    notes: experiment.notes,
    source_model: experiment.source_model,
    variant: { ...experiment.variant, target: { ...experiment.variant.target } },
    rate: experiment.rate,
    sample_by: experiment.sample_by,
    salt: null,
    filters: { ...experiment.filters },
    caps: { ...experiment.caps },
    priority: experiment.priority,
    store_text: experiment.store_text,
    state: experiment.state,
    expires_at: experiment.expires_at,
    allow_shared_capacity: experiment.allow_shared_capacity,
    ...changes,
  };
}

/** The writes an experiment's isolation guards stopped, as `[kind, count]`, largest first. */
export function breachesOf(experiment: Pick<Experiment, 'isolation_breaches'>): [string, number][] {
  return Object.entries(experiment.isolation_breaches ?? {})
    .filter(([, count]) => count > 0)
    .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
}

/** What the guards stopped, in words: "2 request log rows, 1 spend". */
function breachText(breaches: [string, number][]): string {
  return breaches
    .map(([kind, count]) => `${formatCount(count)} × ${labelOf(ISOLATION_BREACH_LABELS, kind)}`)
    .join(', ');
}

type EditorState = { experiment: Experiment | null; startRunning?: boolean };

/** The prompt shown when the gateway asks to confirm a write. */
interface GuardPrompt {
  title: string;
  body: ReactNode;
  confirmLabel: string;
  key?: string;
}

/**
 * Admin → Experiments → Experiments: the kill switch and limits every
 * experiment shares, the experiments with what each is doing now, and the
 * editor. Each experiment's results open in the Results section.
 *
 * Every write goes through one confirmation flow: a write is sent as is, and
 * when the gateway asks the administrator to confirm (starting an experiment,
 * running more shadows or sending them elsewhere, turning experiments on,
 * raising a limit) a dialog asks for the password, or the code or single
 * sign-on the account confirms with, and sends it again. Stopping, deleting
 * and switching off never ask.
 */
export function ExperimentsTab() {
  const [data, setData] = useState<ListExperimentsResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [routes, setRoutes] = useState<ProviderRoute[]>([]);
  const [routesError, setRoutesError] = useState<string | null>(null);
  const [visibility, setVisibility] = useState<AdminModelVisibilityItem[]>([]);
  const [editing, setEditing] = useState<EditorState | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [settingsError, setSettingsError] = useState<string | null>(null);
  const confirmation = useConfirmAction();
  const passwordRef = useRef('');
  const confirmsWithoutPassword = useConfirmsWithoutPassword();
  const spendSso = useSpendAdminSso();
  const loadSeq = useRef(0);

  const load = useCallback(async () => {
    const seq = ++loadSeq.current;
    try {
      const next = await listExperiments();
      if (seq !== loadSeq.current) return;
      setData(next);
      setLoadError(null);
    } catch (err) {
      if (seq === loadSeq.current) setLoadError(experimentErrorMessage(err));
    } finally {
      if (seq === loadSeq.current) setLoading(false);
    }
  }, []);

  // The editor's pickers. Loaded on their own, so a failure costs the pickers
  // (the editor then takes typed ids), not the experiments table.
  const loadRouting = useCallback(async () => {
    const [routeResult, visibilityResult] = await Promise.allSettled([
      listProviderRoutes(),
      listModelVisibility(),
    ]);
    if (routeResult.status === 'fulfilled') {
      setRoutes(routeResult.value.routes);
      setRoutesError(null);
    } else {
      setRoutesError(experimentErrorMessage(routeResult.reason));
    }
    if (visibilityResult.status === 'fulfilled') setVisibility(visibilityResult.value.models);
  }, []);

  useEffect(() => {
    void load();
    void loadRouting();
  }, [load, loadRouting]);

  /**
   * Make a write, asking the administrator to confirm when the gateway wants
   * it. Resolves to why the first attempt failed, or null once it succeeded
   * or the confirmation opened (whose failures stay inside the dialog).
   */
  const guarded = async (
    write: (password?: string) => Promise<void>,
    prompt: GuardPrompt,
  ): Promise<string | null> => {
    let asked = false;
    const failure = await confirmation.perform({
      key: prompt.key,
      run: async () => {
        try {
          await write();
        } catch (err) {
          if (!asksForConfirmation(err)) throw new Error(experimentErrorMessage(err));
          asked = true;
        }
      },
    });
    if (!asked) return failure;
    passwordRef.current = '';
    confirmation.request({
      title: prompt.title,
      confirmLabel: prompt.confirmLabel,
      busyLabel: 'Saving…',
      key: prompt.key,
      body: (
        <div className="space-y-2">
          {prompt.body}
          {confirmsWithoutPassword ? null : <p>Confirm with your password.</p>}
          <ReauthPassword valueRef={passwordRef} label="Your password" />
        </div>
      ),
      run: async () => {
        const given = passwordRef.current;
        if (!given && !confirmsWithoutPassword) {
          throw new Error('Enter your password to confirm.');
        }
        try {
          // An empty password: a code or a fresh single sign-on confirms instead.
          await spendSso(() => write(given));
        } catch (err) {
          throw new Error(experimentErrorMessage(err));
        }
        passwordRef.current = '';
      },
    });
    return null;
  };

  const applySettings = (settings: ExperimentSettings) => {
    setData((current) => (current ? { ...current, settings } : current));
  };

  const setExperimentsOn = async (enabled: boolean) => {
    setSettingsError(null);
    const write = async (password?: string) => {
      applySettings(await updateExperimentSettings({ enabled }, password));
      await load();
    };
    const failure = enabled
      ? await guarded(write, {
          key: 'settings',
          title: 'Turn experiments on?',
          confirmLabel: 'Turn on',
          body: (
            <p>
              Every running experiment starts running its sampled requests in shadow within seconds,
              in every gateway process.
            </p>
          ),
        })
      : await confirmation.perform({ key: 'settings', run: () => write() });
    if (failure) setSettingsError(failure);
  };

  const saveLimits = async (changes: Partial<ExperimentSettings>) => {
    setSettingsError(null);
    const failure = await guarded(
      async (password) => {
        applySettings(await updateExperimentSettings(changes, password));
        await load();
      },
      {
        key: 'settings',
        title: 'Raise the experiment limits?',
        confirmLabel: 'Save limits',
        body: (
          <p>A higher limit lets shadows take more upstream capacity, or keeps results longer.</p>
        ),
      },
    );
    if (failure) setSettingsError(failure);
    return failure === null;
  };

  const startExperiment = async (experiment: Experiment) => {
    setActionError(null);
    const id = experiment.experiment_id;
    if (hasExpired(experiment)) {
      // A running experiment needs an expiry ahead; the editor sets one to review.
      setEditing({ experiment, startRunning: true });
      return;
    }
    const failure = await guarded(
      async (password) => {
        await saveExperiment(id, payloadFromExperiment(experiment, { state: 'running' }), password);
        await load();
        toast.success(`Started ${id}`);
      },
      {
        key: `start:${id}`,
        title: `Start experiment ${id}?`,
        confirmLabel: 'Start experiment',
        body: (
          <>
            <p>
              It runs {formatPercent(experiment.rate)} of the requests to{' '}
              <code className="text-[12px]">{experiment.source_model}</code> again in shadow, sent
              to{' '}
              <code className="text-[12px]">
                {variantLabel(experiment.variant, experiment.source_model)}
              </code>
              , until {formatWhen(experiment.expires_at)}.
            </p>
            <PromptChangeList
              changes={promptChanges(experiment.variant)}
              research={id.startsWith(RESEARCH_ID_PREFIX)}
            />
          </>
        ),
      },
    );
    if (failure) setActionError(`${id}: ${failure}`);
  };

  const stopOne = async (experiment: Experiment) => {
    setActionError(null);
    const id = experiment.experiment_id;
    const failure = await confirmation.perform({
      key: `stop:${id}`,
      run: async () => {
        await stopExperiment(id);
        await load();
      },
    });
    if (failure) setActionError(`${id}: ${failure}`);
  };

  const deleteOne = (experimentId: string, hasResults: boolean) => {
    setActionError(null);
    confirmation.request({
      title: `Delete experiment ${experimentId}?`,
      tone: 'danger',
      confirmLabel: 'Delete experiment',
      busyLabel: 'Deleting…',
      requireText: experimentId,
      key: `delete:${experimentId}`,
      body: hasResults ? (
        <p>
          The experiment stops at once, and its results are deleted with it. Stop it instead to keep
          them.
        </p>
      ) : (
        <p>The stored row is removed, with any results it has.</p>
      ),
      run: async () => {
        let removed: DeleteExperimentResponse;
        try {
          removed = await deleteExperiment(experimentId);
        } catch (err) {
          throw new Error(experimentErrorMessage(err));
        }
        await load();
        if (!removed.results_deleted) {
          toast.success(
            `Deleted ${experimentId}. Some of its results are left; the hourly retention job removes them.`,
          );
        } else {
          toast.success(`Deleted ${experimentId}`);
        }
      },
    });
  };

  const submitEditor = async (
    experimentId: string,
    payload: SaveExperimentPayload,
    hooks: ExperimentSaveHooks,
  ): Promise<string | null> => {
    const starting = payload.state === 'running';
    return guarded(
      async (password) => {
        try {
          await saveExperiment(experimentId, payload, password);
        } catch (err) {
          if (err instanceof APIError && err.statusCode === 409) await hooks.onConflict();
          throw err;
        }
        setEditing(null);
        await load();
        toast.success(`Saved ${experimentId}`);
      },
      {
        key: `save:${experimentId}`,
        title: starting
          ? `Save and run experiment ${experimentId}?`
          : `Save experiment ${experimentId}?`,
        confirmLabel: 'Save experiment',
        body: (
          <p>
            This save starts the experiment, or runs more of the requests to{' '}
            <code className="text-[12px]">{payload.source_model}</code> in shadow, or sends them
            elsewhere, than the stored experiment does.
          </p>
        ),
      },
    );
  };

  const experiments = data?.experiments ?? [];
  const unreadable = data?.unreadable ?? [];
  const limits = data?.limits;
  const atLimit = limits ? experiments.length + unreadable.length >= limits.max_experiments : true;
  const breached = experiments.filter((experiment) => breachesOf(experiment).length > 0);

  // The editor and the confirmation are fixed overlays, so they sit outside the
  // spaced column: its `space-y-6` margin would push a fixed box down from the
  // top of the window and leave a strip of the page uncovered.
  return (
    <>
      <div className="space-y-6">
        <AdminSection
          title="Experiments"
          description={
            <>
              An experiment runs a sampled share of one model&apos;s requests again, in shadow, with
              one part of the gateway changed (its variant), and records both outcomes side by side.
              Users&apos; answers, bills and quota come from their own requests alone.
            </>
          }
          actions={
            <button
              type="button"
              className={BUTTON_PRIMARY}
              disabled={!data || atLimit || confirmation.busy}
              title={
                atLimit && limits
                  ? `At most ${limits.max_experiments} experiments; delete one first`
                  : ''
              }
              onClick={() => setEditing({ experiment: null })}
            >
              New experiment
            </button>
          }
        >
          {loading && !data ? (
            <AdminLoading label="Loading experiments…" />
          ) : !data ? (
            <AdminNotice
              role="alert"
              action={
                <button type="button" className={NOTICE_ACTION} onClick={() => void load()}>
                  Retry
                </button>
              }
            >
              Could not load the experiments: {loadError}
            </AdminNotice>
          ) : (
            <div className="space-y-4">
              {loadError ? (
                <AdminNotice
                  action={
                    <button type="button" className={NOTICE_ACTION} onClick={() => void load()}>
                      Retry
                    </button>
                  }
                >
                  Could not refresh the experiments: {loadError}
                </AdminNotice>
              ) : null}
              <ExperimentsSettingsCard
                settings={data.settings}
                snapshotFresh={data.snapshot_fresh}
                busy={confirmation.busy}
                saving={confirmation.savingKey === 'settings'}
                error={settingsError}
                onDismissError={() => setSettingsError(null)}
                onToggle={(enabled) => void setExperimentsOn(enabled)}
                onSaveLimits={saveLimits}
              />
              {breached.length > 0 ? (
                <AdminNotice role="alert">
                  <p className="font-medium">
                    This gateway process stopped writes that shadows must never make. Report it:
                    each is a fault in how shadows are wired.
                  </p>
                  <ul className="mt-1 space-y-0.5">
                    {breached.map((experiment) => (
                      <li key={experiment.experiment_id}>
                        <code className="text-[12px]">{experiment.experiment_id}</code>:{' '}
                        {breachText(breachesOf(experiment))}
                      </li>
                    ))}
                  </ul>
                  <p className="mt-1">
                    The gateway logs each kind once per experiment as{' '}
                    <code className="text-[12px]">experiment_isolation_breach</code>.
                  </p>
                </AdminNotice>
              ) : null}
              {actionError ? (
                <AdminNotice role="alert" onDismiss={() => setActionError(null)}>
                  {actionError}
                </AdminNotice>
              ) : null}
              {unreadable.length > 0 ? (
                <AdminNotice tone="warning">
                  <p className="font-medium">
                    {unreadable.length === 1
                      ? 'One stored experiment cannot be read, so it never runs. Delete it, or restore it from a backup.'
                      : `${unreadable.length} stored experiments cannot be read, so they never run. Delete them, or restore them from a backup.`}
                  </p>
                  <ul className="mt-1 space-y-1">
                    {unreadable.map((row) => (
                      <li key={row.experiment_id} className="flex flex-wrap items-center gap-2">
                        <code className="text-[12px]">{row.experiment_id}</code>
                        <span className="text-amber-700">{row.reason}</span>
                        <button
                          type="button"
                          className={ROW_ACTION_DANGER}
                          disabled={confirmation.busy}
                          onClick={() => deleteOne(row.experiment_id, false)}
                        >
                          Delete
                        </button>
                      </li>
                    ))}
                  </ul>
                </AdminNotice>
              ) : null}
              <ExperimentsTable
                experiments={experiments}
                researchSource={data?.research_source}
                busy={confirmation.busy}
                savingKey={confirmation.savingKey}
                onEdit={(experiment) => setEditing({ experiment })}
                onStart={(experiment) => void startExperiment(experiment)}
                onStop={(experiment) => void stopOne(experiment)}
                onDelete={(experiment) => deleteOne(experiment.experiment_id, true)}
              />
            </div>
          )}
        </AdminSection>
      </div>

      {editing && data ? (
        <ExperimentEditor
          initial={editing.experiment}
          startRunning={editing.startRunning ?? false}
          limits={data.limits}
          globalMaxInFlight={data.settings.max_in_flight}
          routes={routes}
          routesError={routesError}
          visibility={visibility}
          existingIds={[
            ...experiments.map((experiment) => experiment.experiment_id),
            ...unreadable.map((row) => row.experiment_id),
          ]}
          busy={confirmation.busy}
          confirmOpen={confirmation.open}
          onSubmit={submitEditor}
          onClose={() => {
            if (!confirmation.busy) setEditing(null);
          }}
        />
      ) : null}

      {/* Last, so it stacks over the editor whose save it confirms. */}
      {confirmation.dialog}
    </>
  );
}

const SETTING_LIMITS = {
  max_in_flight: { min: 1, max: 256 },
  retention_days: { min: 1, max: 365 },
} as const;

function parseWhole(value: string, min: number, max: number): number | null {
  if (!/^\d+$/.test(value.trim())) return null;
  const parsed = Number.parseInt(value, 10);
  return parsed >= min && parsed <= max ? parsed : null;
}

/** The kill switch and the two limits every experiment shares. */
function ExperimentsSettingsCard({
  settings,
  snapshotFresh,
  busy,
  saving,
  error,
  onDismissError,
  onToggle,
  onSaveLimits,
}: {
  settings: ExperimentSettings;
  snapshotFresh: boolean;
  busy: boolean;
  saving: boolean;
  error: string | null;
  onDismissError: () => void;
  onToggle: (enabled: boolean) => void;
  onSaveLimits: (changes: Partial<ExperimentSettings>) => Promise<boolean>;
}) {
  const [inFlight, setInFlight] = useState(String(settings.max_in_flight));
  const [retention, setRetention] = useState(String(settings.retention_days));

  // A reload (another administrator's change, or this one's) resets the fields.
  useEffect(() => {
    setInFlight(String(settings.max_in_flight));
    setRetention(String(settings.retention_days));
  }, [settings.max_in_flight, settings.retention_days]);

  const inFlightValue = parseWhole(
    inFlight,
    SETTING_LIMITS.max_in_flight.min,
    SETTING_LIMITS.max_in_flight.max,
  );
  const retentionValue = parseWhole(
    retention,
    SETTING_LIMITS.retention_days.min,
    SETTING_LIMITS.retention_days.max,
  );
  const changes: Partial<ExperimentSettings> = {};
  if (inFlightValue !== null && inFlightValue !== settings.max_in_flight) {
    changes.max_in_flight = inFlightValue;
  }
  if (retentionValue !== null && retentionValue !== settings.retention_days) {
    changes.retention_days = retentionValue;
  }
  const invalid = inFlightValue === null || retentionValue === null;
  const dirty = Object.keys(changes).length > 0;

  return (
    <div className={`${PANEL} space-y-3 p-4`} aria-label="Experiment settings" role="group">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="min-w-0">
          <div className="flex items-center gap-2">
            <h3 className="text-[13px] font-semibold text-gray-900">All experiments</h3>
            <span
              className={`${PILL} ${
                settings.enabled ? 'bg-emerald-50 text-emerald-700' : 'bg-gray-100 text-gray-600'
              }`}
            >
              {settings.enabled ? 'On' : 'Off'}
            </span>
          </div>
          <p className="mt-0.5 text-[12px] text-gray-500">
            {settings.enabled
              ? 'Running experiments run their sampled requests in shadow.'
              : 'No experiment runs anything while experiments are off; experiments keep their settings.'}
          </p>
        </div>
        <button
          type="button"
          className={settings.enabled ? BUTTON_SECONDARY : BUTTON_PRIMARY}
          disabled={busy}
          onClick={() => onToggle(!settings.enabled)}
        >
          {saving ? 'Saving…' : settings.enabled ? 'Turn off' : 'Turn on'}
        </button>
      </div>
      {!snapshotFresh ? (
        <AdminNotice tone="warning">
          This gateway process has not read the experiments for a minute, so it runs no shadows
          until it does.
        </AdminNotice>
      ) : null}
      <form
        className="flex flex-wrap items-end gap-4"
        onSubmit={(event) => {
          event.preventDefault();
          if (!dirty || invalid) return;
          void onSaveLimits(changes);
        }}
      >
        <label className="block">
          <span className={FORM_LABEL}>Shadows at once, per process</span>
          <input
            className={`${CONTROL} w-28`}
            inputMode="numeric"
            value={inFlight}
            onChange={(event) => setInFlight(event.target.value)}
            disabled={busy}
            aria-invalid={inFlightValue === null}
          />
        </label>
        <label className="block">
          <span className={FORM_LABEL}>Keep results for (days)</span>
          <input
            className={`${CONTROL} w-28`}
            inputMode="numeric"
            value={retention}
            onChange={(event) => setRetention(event.target.value)}
            disabled={busy}
            aria-invalid={retentionValue === null}
          />
        </label>
        <button type="submit" className={BUTTON_SECONDARY} disabled={busy || !dirty || invalid}>
          Save limits
        </button>
        <p className={`${FIELD_HINT} basis-full`}>
          The cap counts every experiment&apos;s shadows in one gateway process (
          {SETTING_LIMITS.max_in_flight.min}–{SETTING_LIMITS.max_in_flight.max}); a sample is
          skipped, never queued, when it is full. Results older than the retention (
          {SETTING_LIMITS.retention_days.min}–{SETTING_LIMITS.retention_days.max} days) are deleted
          every hour.
        </p>
      </form>
      {error ? (
        <AdminNotice role="alert" onDismiss={onDismissError}>
          {error}
        </AdminNotice>
      ) : null}
    </div>
  );
}

function StatusCell({ experiment }: { experiment: Experiment }) {
  const reason = experiment.inactive_reason;
  const tone = experiment.active
    ? 'bg-emerald-50 text-emerald-700'
    : reason === 'variant_unavailable'
      ? 'bg-red-50 text-red-700'
      : reason === 'experiments_disabled' || reason === 'snapshot_stale'
        ? 'bg-amber-50 text-amber-800'
        : 'bg-gray-100 text-gray-600';
  const breaches = breachesOf(experiment);
  return (
    <div className="space-y-1">
      <span
        className={`${PILL} ${tone}`}
        title={
          reason ? (INACTIVE_REASON_TITLES[reason] ?? reason) : 'Running sampled requests in shadow'
        }
      >
        {experiment.active ? 'Running' : labelOf(INACTIVE_REASON_LABELS, reason)}
      </span>
      {experiment.state === 'running' && !experiment.active && reason !== 'expired' ? (
        <p className="text-[11px] text-gray-500">Saved running</p>
      ) : null}
      {experiment.variant_problem ? (
        <p className="max-w-xs text-[11px] text-red-700">{experiment.variant_problem}</p>
      ) : null}
      {breaches.length > 0 ? (
        <span
          className={`${PILL} bg-red-50 text-red-700`}
          title={`Writes this process's isolation guards stopped: ${breachText(breaches)}. Report it.`}
        >
          Isolation breach
        </span>
      ) : null}
      {!experiment.applied_here ? (
        <p
          className="text-[11px] text-gray-500"
          title="Another process saved it; this one reloads within seconds."
        >
          Not yet applied here
        </p>
      ) : null}
    </div>
  );
}

function TodayCell({ experiment }: { experiment: Experiment }) {
  const spend = experiment.spend_today;
  if (!spend) return <span className="text-gray-400">—</span>;
  const { daily_requests: requestCap, daily_budget_usd: budget } = experiment.caps;
  return (
    <div className="space-y-0.5 tabular-nums">
      <div>
        {formatCount(spend.copied)}
        {requestCap !== null ? (
          <span className="text-gray-400"> / {formatCount(requestCap)}</span>
        ) : null}{' '}
        <span className="text-gray-500">shadows</span>
      </div>
      <div className="text-[12px] text-gray-500">
        {formatUsd(spend.cost_usd)}
        {budget !== null ? <span className="text-gray-400"> / {formatUsd(budget)}</span> : null}
      </div>
    </div>
  );
}

function ExperimentsTable({
  experiments,
  researchSource,
  busy,
  savingKey,
  onEdit,
  onStart,
  onStop,
  onDelete,
}: {
  experiments: Experiment[];
  researchSource?: string | null;
  busy: boolean;
  savingKey: string | null;
  onEdit: (experiment: Experiment) => void;
  onStart: (experiment: Experiment) => void;
  onStop: (experiment: Experiment) => void;
  onDelete: (experiment: Experiment) => void;
}) {
  if (experiments.length === 0) {
    return (
      <AdminEmptyState title="No experiments yet.">
        Create one to run a share of a model&apos;s requests in shadow on a candidate route, another
        model or another router.
      </AdminEmptyState>
    );
  }
  return (
    <div className={`${PANEL} overflow-x-auto`}>
      <table className="min-w-full divide-y divide-gray-100" aria-label="Experiments">
        <thead>
          <tr>
            <th className={TABLE_HEAD_CELL}>Experiment</th>
            <th className={TABLE_HEAD_CELL}>Requests and variant</th>
            <th className={TABLE_HEAD_CELL}>Status</th>
            <th className={TABLE_HEAD_CELL}>Today (UTC)</th>
            <th className={TABLE_HEAD_CELL}>Expires</th>
            <th className={`${TABLE_HEAD_CELL} text-right`}>Actions</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-gray-100">
          {experiments.map((experiment) => {
            const id = experiment.experiment_id;
            // Each action has its own key, so a save or a delete in flight never
            // reads as the row's stop or start.
            const stopping = savingKey === `stop:${id}`;
            const starting = savingKey === `start:${id}`;
            return (
              <tr key={id} className="align-top">
                <td className={TABLE_CELL}>
                  <div className="font-medium text-gray-900">{experiment.name}</div>
                  <code className="text-[11px] text-gray-500">{id}</code>
                  <span className="ml-1.5 text-[11px] text-gray-400">v{experiment.version}</span>
                  {id.startsWith(RESEARCH_ID_PREFIX) ? (
                    <span
                      className={`${PILL} ml-1.5 bg-teal-50 text-teal-700`}
                      title={researchNote(researchSource)}
                    >
                      {researchSource ? `Research (${researchSource})` : 'Research'}
                    </span>
                  ) : null}
                  {experiment.notes ? (
                    <p
                      className="mt-0.5 max-w-xs truncate text-[11px] text-gray-500"
                      title={experiment.notes}
                    >
                      {experiment.notes}
                    </p>
                  ) : null}
                </td>
                <td className={TABLE_CELL}>
                  <div>
                    <span className="tabular-nums">{formatPercent(experiment.rate)}</span> of{' '}
                    <code className="text-[12px]">{experiment.source_model}</code>
                  </div>
                  <div className="text-[11px] text-gray-500">
                    {surfacesLabel(experiment.filters.surfaces, EXPERIMENT_SURFACES)}
                  </div>
                  <div className="mt-0.5 flex flex-wrap items-center gap-1.5 text-[12px] text-gray-500">
                    <span className={`${PILL} bg-indigo-50 text-indigo-700`}>
                      {labelOf(KIND_LABELS, experiment.variant.kind)}
                    </span>
                    <code className="text-[12px]">
                      {variantLabel(experiment.variant, experiment.source_model)}
                    </code>
                  </div>
                  {promptChanges(experiment.variant).map((change) => (
                    <div
                      key={change.part}
                      className="mt-0.5 max-w-xs text-[11px] text-gray-600"
                      title={change.text}
                    >
                      {change.part}, {change.place}: <q>{preview(change.text)}</q>
                    </div>
                  ))}
                  {experiment.warnings.length > 0 ? (
                    <div className="mt-1 flex flex-wrap gap-1">
                      {experiment.warnings.map((warning) => (
                        <span
                          key={warning}
                          className={`${PILL} bg-amber-50 text-amber-800`}
                          title={WARNING_TEXT[warning]?.detail ?? warning}
                        >
                          {WARNING_TEXT[warning]?.label ?? warning}
                        </span>
                      ))}
                    </div>
                  ) : null}
                </td>
                <td className={TABLE_CELL}>
                  <StatusCell experiment={experiment} />
                </td>
                <td className={TABLE_CELL}>
                  <TodayCell experiment={experiment} />
                </td>
                <td className={`${TABLE_CELL} whitespace-nowrap`}>
                  {formatWhen(experiment.expires_at)}
                  {hasExpired(experiment) ? (
                    <div className="text-[11px] text-gray-500">passed</div>
                  ) : null}
                </td>
                <td className={`${TABLE_CELL} whitespace-nowrap text-right`}>
                  <Link href={experimentResultsHref(id)} prefetch={false} className={ROW_ACTION}>
                    Results
                  </Link>
                  <button
                    type="button"
                    className={ROW_ACTION}
                    disabled={busy}
                    onClick={() => onEdit(experiment)}
                  >
                    Edit
                  </button>
                  {experiment.state === 'running' ? (
                    <button
                      type="button"
                      className={ROW_ACTION}
                      disabled={busy}
                      onClick={() => onStop(experiment)}
                    >
                      {stopping ? 'Stopping…' : 'Stop'}
                    </button>
                  ) : (
                    <button
                      type="button"
                      className={ROW_ACTION}
                      disabled={busy}
                      onClick={() => onStart(experiment)}
                    >
                      {starting ? 'Starting…' : 'Start'}
                    </button>
                  )}
                  <button
                    type="button"
                    className={ROW_ACTION_DANGER}
                    disabled={busy}
                    onClick={() => onDelete(experiment)}
                  >
                    Delete
                  </button>
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
