'use client';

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
import { TrafficMirrorPairsPanel } from '@/components/features/admin/TrafficMirrorPairsPanel';
import { TrafficMirrorSummaryPanel } from '@/components/features/admin/TrafficMirrorSummaryPanel';
import {
  INACTIVE_REASON_LABELS,
  INACTIVE_REASON_TITLES,
  SUMMARY_WINDOW_OPTIONS,
  WARNING_TEXT,
  formatCount,
  formatPercent,
  formatUsd,
  formatWhen,
  hasExpired,
  labelOf,
  targetLabel,
} from '@/components/features/admin/trafficMirrorText';
import {
  deleteTrafficMirror,
  listModelVisibility,
  listProviderRoutes,
  listTrafficMirrors,
  saveTrafficMirror,
  stopTrafficMirror,
  updateTrafficMirrorSettings,
  type AdminModelVisibilityItem,
  type DeleteTrafficMirrorResponse,
  type ListTrafficMirrorsResponse,
  type ProviderRoute,
  type SaveTrafficMirrorPayload,
  type TrafficMirrorSettings,
  type TrafficMirrorSummaryHours,
  type TrafficMirrorTest,
} from '@/lib/api/admin';
import { APIError, getErrorMessage } from '@/lib/utils/errors';

import { TrafficMirrorEditor, type MirrorSaveHooks } from './TrafficMirrorEditor';

/** The gateway's own sentence: the shared mapping reads any 409 as a sign-up conflict. */
export function mirrorErrorMessage(err: unknown): string {
  return err instanceof APIError && err.message ? err.message : getErrorMessage(err);
}

/** Whether the gateway asks the signed-in administrator to confirm the write. */
function asksForConfirmation(err: unknown): boolean {
  return err instanceof APIError && err.code === 'ADMIN_CONFIRMATION_REQUIRED';
}

/** The save that writes `test` back as stored, with the changes given. */
export function payloadFromTest(
  test: TrafficMirrorTest,
  changes: Partial<SaveTrafficMirrorPayload> = {},
): SaveTrafficMirrorPayload {
  return {
    expected_version: test.version,
    name: test.name,
    notes: test.notes,
    source_model: test.source_model,
    target: { ...test.target },
    rate: test.rate,
    sample_by: test.sample_by,
    salt: null,
    filters: { ...test.filters },
    caps: { ...test.caps },
    priority: test.priority,
    store_text: test.store_text,
    state: test.state,
    expires_at: test.expires_at,
    allow_shared_capacity: test.allow_shared_capacity,
    ...changes,
  };
}

type EditorState = { test: TrafficMirrorTest | null; startRunning?: boolean };

/** The prompt shown when the gateway asks to confirm a write. */
interface GuardPrompt {
  title: string;
  body: ReactNode;
  confirmLabel: string;
  key?: string;
}

/**
 * Admin → Routing → Mirrors: the kill switch and limits every test shares, the
 * tests with what each is doing now, the editor, and one test's results.
 *
 * Every write goes through one confirmation flow: a write is sent as is, and
 * when the gateway asks the administrator to confirm (starting a test, copying
 * more or elsewhere, turning mirroring on, raising a limit) a dialog asks for
 * the password, or the code or single sign-on the account confirms with, and
 * sends it again. Stopping, deleting and switching off never ask.
 */
export function TrafficMirrorsTab() {
  const [data, setData] = useState<ListTrafficMirrorsResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [routes, setRoutes] = useState<ProviderRoute[]>([]);
  const [routesError, setRoutesError] = useState<string | null>(null);
  const [visibility, setVisibility] = useState<AdminModelVisibilityItem[]>([]);
  const [editing, setEditing] = useState<EditorState | null>(null);
  const [resultsFor, setResultsFor] = useState<string | null>(null);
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
      const next = await listTrafficMirrors();
      if (seq !== loadSeq.current) return;
      setData(next);
      setLoadError(null);
    } catch (err) {
      if (seq === loadSeq.current) setLoadError(mirrorErrorMessage(err));
    } finally {
      if (seq === loadSeq.current) setLoading(false);
    }
  }, []);

  // The editor's pickers. Loaded on their own, so a failure costs the pickers
  // (the editor then takes typed ids), not the tests table.
  const loadRouting = useCallback(async () => {
    const [routeResult, visibilityResult] = await Promise.allSettled([
      listProviderRoutes(),
      listModelVisibility(),
    ]);
    if (routeResult.status === 'fulfilled') {
      setRoutes(routeResult.value.routes);
      setRoutesError(null);
    } else {
      setRoutesError(mirrorErrorMessage(routeResult.reason));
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
          if (!asksForConfirmation(err)) throw new Error(mirrorErrorMessage(err));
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
          throw new Error(mirrorErrorMessage(err));
        }
        passwordRef.current = '';
      },
    });
    return null;
  };

  const applySettings = (settings: TrafficMirrorSettings) => {
    setData((current) => (current ? { ...current, settings } : current));
  };

  const setMirroring = async (enabled: boolean) => {
    setSettingsError(null);
    const write = async (password?: string) => {
      applySettings(await updateTrafficMirrorSettings({ enabled }, password));
      await load();
    };
    const failure = enabled
      ? await guarded(write, {
          key: 'settings',
          title: 'Turn traffic mirroring on?',
          confirmLabel: 'Turn on',
          body: (
            <p>
              Every running test starts copying its sampled requests within seconds, in every
              gateway process.
            </p>
          ),
        })
      : await confirmation.perform({ key: 'settings', run: () => write() });
    if (failure) setSettingsError(failure);
  };

  const saveLimits = async (changes: Partial<TrafficMirrorSettings>) => {
    setSettingsError(null);
    const failure = await guarded(
      async (password) => {
        applySettings(await updateTrafficMirrorSettings(changes, password));
        await load();
      },
      {
        key: 'settings',
        title: 'Raise the mirroring limits?',
        confirmLabel: 'Save limits',
        body: (
          <p>A higher limit lets copies take more upstream capacity, or keeps results longer.</p>
        ),
      },
    );
    if (failure) setSettingsError(failure);
    return failure === null;
  };

  const startTest = async (test: TrafficMirrorTest) => {
    setActionError(null);
    if (hasExpired(test)) {
      // A running test needs an expiry ahead; the editor sets one to review.
      setEditing({ test, startRunning: true });
      return;
    }
    const failure = await guarded(
      async (password) => {
        await saveTrafficMirror(
          test.test_id,
          payloadFromTest(test, { state: 'running' }),
          password,
        );
        await load();
        toast.success(`Started ${test.test_id}`);
      },
      {
        key: `start:${test.test_id}`,
        title: `Start mirror test ${test.test_id}?`,
        confirmLabel: 'Start test',
        body: (
          <p>
            It copies {formatPercent(test.rate)} of the requests to{' '}
            <code className="text-[12px]">{test.source_model}</code> to{' '}
            <code className="text-[12px]">{targetLabel(test.target, test.source_model)}</code> until{' '}
            {formatWhen(test.expires_at)}.
          </p>
        ),
      },
    );
    if (failure) setActionError(`${test.test_id}: ${failure}`);
  };

  const stopTest = async (test: TrafficMirrorTest) => {
    setActionError(null);
    const failure = await confirmation.perform({
      key: `stop:${test.test_id}`,
      run: async () => {
        await stopTrafficMirror(test.test_id);
        await load();
      },
    });
    if (failure) setActionError(`${test.test_id}: ${failure}`);
  };

  const deleteTest = (testId: string, hasResults: boolean) => {
    setActionError(null);
    confirmation.request({
      title: `Delete mirror test ${testId}?`,
      tone: 'danger',
      confirmLabel: 'Delete test',
      busyLabel: 'Deleting…',
      requireText: testId,
      key: `delete:${testId}`,
      body: hasResults ? (
        <p>
          The test stops copying at once, and its results are deleted with it. Stop it instead to
          keep them.
        </p>
      ) : (
        <p>The stored row is removed, with any results it has.</p>
      ),
      run: async () => {
        let removed: DeleteTrafficMirrorResponse;
        try {
          removed = await deleteTrafficMirror(testId);
        } catch (err) {
          throw new Error(mirrorErrorMessage(err));
        }
        if (resultsFor === testId) setResultsFor(null);
        await load();
        if (!removed.results_deleted) {
          toast.success(
            `Deleted ${testId}. Some of its results are left; the hourly retention job removes them.`,
          );
        } else {
          toast.success(`Deleted ${testId}`);
        }
      },
    });
  };

  const submitEditor = async (
    testId: string,
    payload: SaveTrafficMirrorPayload,
    hooks: MirrorSaveHooks,
  ): Promise<string | null> => {
    const starting = payload.state === 'running';
    return guarded(
      async (password) => {
        try {
          await saveTrafficMirror(testId, payload, password);
        } catch (err) {
          if (err instanceof APIError && err.statusCode === 409) await hooks.onConflict();
          throw err;
        }
        setEditing(null);
        await load();
        toast.success(`Saved ${testId}`);
      },
      {
        key: `save:${testId}`,
        title: starting ? `Save and run mirror test ${testId}?` : `Save mirror test ${testId}?`,
        confirmLabel: 'Save test',
        body: (
          <p>
            This save starts the test, or copies more of the requests to{' '}
            <code className="text-[12px]">{payload.source_model}</code>, or copies them elsewhere,
            than the stored test does.
          </p>
        ),
      },
    );
  };

  const tests = data?.tests ?? [];
  const unreadable = data?.unreadable ?? [];
  const limits = data?.limits;
  const atTestLimit = limits ? tests.length + unreadable.length >= limits.max_tests : true;
  const shown = resultsFor ? tests.find((test) => test.test_id === resultsFor) : undefined;

  // The editor and the confirmation are fixed overlays, so they sit outside the
  // spaced column: its `space-y-6` margin would push a fixed box down from the
  // top of the window and leave a strip of the page uncovered.
  return (
    <>
      <div className="space-y-6">
        <AdminSection
          title="Mirror tests"
          description={
            <>
              A mirror test copies a sampled share of one model&apos;s requests to a second target,
              throws the copy&apos;s answer away, and records both outcomes side by side.
              Users&apos; answers, latency, bills and quota come from their own requests alone.
            </>
          }
          actions={
            <button
              type="button"
              className={BUTTON_PRIMARY}
              disabled={!data || atTestLimit || confirmation.busy}
              title={
                atTestLimit && limits ? `At most ${limits.max_tests} tests; delete one first` : ''
              }
              onClick={() => setEditing({ test: null })}
            >
              New test
            </button>
          }
        >
          {loading && !data ? (
            <AdminLoading label="Loading mirror tests…" />
          ) : !data ? (
            <AdminNotice
              role="alert"
              action={
                <button type="button" className={NOTICE_ACTION} onClick={() => void load()}>
                  Retry
                </button>
              }
            >
              Could not load the mirror tests: {loadError}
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
                  Could not refresh the mirror tests: {loadError}
                </AdminNotice>
              ) : null}
              <MirroringSettingsCard
                settings={data.settings}
                snapshotFresh={data.snapshot_fresh}
                busy={confirmation.busy}
                saving={confirmation.savingKey === 'settings'}
                error={settingsError}
                onDismissError={() => setSettingsError(null)}
                onToggle={(enabled) => void setMirroring(enabled)}
                onSaveLimits={saveLimits}
              />
              {actionError ? (
                <AdminNotice role="alert" onDismiss={() => setActionError(null)}>
                  {actionError}
                </AdminNotice>
              ) : null}
              {unreadable.length > 0 ? (
                <AdminNotice tone="warning">
                  <p className="font-medium">
                    {unreadable.length === 1
                      ? 'One stored test cannot be read, so it never runs. Delete it, or restore it from a backup.'
                      : `${unreadable.length} stored tests cannot be read, so they never run. Delete them, or restore them from a backup.`}
                  </p>
                  <ul className="mt-1 space-y-1">
                    {unreadable.map((row) => (
                      <li key={row.test_id} className="flex flex-wrap items-center gap-2">
                        <code className="text-[12px]">{row.test_id}</code>
                        <span className="text-amber-700">{row.reason}</span>
                        <button
                          type="button"
                          className={ROW_ACTION_DANGER}
                          disabled={confirmation.busy}
                          onClick={() => deleteTest(row.test_id, false)}
                        >
                          Delete
                        </button>
                      </li>
                    ))}
                  </ul>
                </AdminNotice>
              ) : null}
              <TestsTable
                tests={tests}
                busy={confirmation.busy}
                savingKey={confirmation.savingKey}
                resultsFor={resultsFor}
                onResults={(test) =>
                  setResultsFor((current) => (current === test.test_id ? null : test.test_id))
                }
                onEdit={(test) => setEditing({ test })}
                onStart={(test) => void startTest(test)}
                onStop={(test) => void stopTest(test)}
                onDelete={(test) => deleteTest(test.test_id, true)}
              />
            </div>
          )}
        </AdminSection>

        {shown ? (
          <TrafficMirrorResults
            key={shown.test_id}
            test={shown}
            onClose={() => setResultsFor(null)}
          />
        ) : null}
      </div>

      {editing && data ? (
        <TrafficMirrorEditor
          initial={editing.test}
          startRunning={editing.startRunning ?? false}
          limits={data.limits}
          routes={routes}
          routesError={routesError}
          visibility={visibility}
          existingIds={[...tests.map((test) => test.test_id), ...unreadable.map((r) => r.test_id)]}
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

/** The kill switch and the two limits every test shares. */
function MirroringSettingsCard({
  settings,
  snapshotFresh,
  busy,
  saving,
  error,
  onDismissError,
  onToggle,
  onSaveLimits,
}: {
  settings: TrafficMirrorSettings;
  snapshotFresh: boolean;
  busy: boolean;
  saving: boolean;
  error: string | null;
  onDismissError: () => void;
  onToggle: (enabled: boolean) => void;
  onSaveLimits: (changes: Partial<TrafficMirrorSettings>) => Promise<boolean>;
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
  const changes: Partial<TrafficMirrorSettings> = {};
  if (inFlightValue !== null && inFlightValue !== settings.max_in_flight) {
    changes.max_in_flight = inFlightValue;
  }
  if (retentionValue !== null && retentionValue !== settings.retention_days) {
    changes.retention_days = retentionValue;
  }
  const invalid = inFlightValue === null || retentionValue === null;
  const dirty = Object.keys(changes).length > 0;

  return (
    <div className={`${PANEL} space-y-3 p-4`} aria-label="Mirroring settings" role="group">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="min-w-0">
          <div className="flex items-center gap-2">
            <h3 className="text-[13px] font-semibold text-gray-900">Traffic mirroring</h3>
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
              ? 'Running tests copy their sampled requests.'
              : 'No test copies anything while mirroring is off; tests keep their settings.'}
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
          This gateway process has not read the tests for a minute, so it copies nothing until it
          does.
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
          <span className={FORM_LABEL}>Copies at once, per process</span>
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
          The cap counts every test&apos;s copies in one gateway process (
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

function StatusCell({ test }: { test: TrafficMirrorTest }) {
  const reason = test.inactive_reason;
  const tone = test.active
    ? 'bg-emerald-50 text-emerald-700'
    : reason === 'target_unavailable'
      ? 'bg-red-50 text-red-700'
      : reason === 'mirroring_disabled' || reason === 'snapshot_stale'
        ? 'bg-amber-50 text-amber-800'
        : 'bg-gray-100 text-gray-600';
  return (
    <div className="space-y-1">
      <span
        className={`${PILL} ${tone}`}
        title={reason ? (INACTIVE_REASON_TITLES[reason] ?? reason) : 'Copying sampled requests'}
      >
        {test.active ? 'Copying' : labelOf(INACTIVE_REASON_LABELS, reason)}
      </span>
      {test.state === 'running' && !test.active && reason !== 'expired' ? (
        <p className="text-[11px] text-gray-500">Saved running</p>
      ) : null}
      {test.target_problem ? (
        <p className="max-w-xs text-[11px] text-red-700">{test.target_problem}</p>
      ) : null}
      {!test.applied_here ? (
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

function TodayCell({ test }: { test: TrafficMirrorTest }) {
  const spend = test.spend_today;
  if (!spend) return <span className="text-gray-400">—</span>;
  const { daily_requests: requestCap, daily_budget_usd: budget } = test.caps;
  return (
    <div className="space-y-0.5 tabular-nums">
      <div>
        {formatCount(spend.mirrored)}
        {requestCap !== null ? (
          <span className="text-gray-400"> / {formatCount(requestCap)}</span>
        ) : null}{' '}
        <span className="text-gray-500">copies</span>
      </div>
      <div className="text-[12px] text-gray-500">
        {formatUsd(spend.cost_usd)}
        {budget !== null ? <span className="text-gray-400"> / {formatUsd(budget)}</span> : null}
      </div>
    </div>
  );
}

function TestsTable({
  tests,
  busy,
  savingKey,
  resultsFor,
  onResults,
  onEdit,
  onStart,
  onStop,
  onDelete,
}: {
  tests: TrafficMirrorTest[];
  busy: boolean;
  savingKey: string | null;
  resultsFor: string | null;
  onResults: (test: TrafficMirrorTest) => void;
  onEdit: (test: TrafficMirrorTest) => void;
  onStart: (test: TrafficMirrorTest) => void;
  onStop: (test: TrafficMirrorTest) => void;
  onDelete: (test: TrafficMirrorTest) => void;
}) {
  if (tests.length === 0) {
    return (
      <AdminEmptyState title="No mirror tests yet.">
        Create one to copy a share of a model&apos;s requests to a candidate route, another model or
        another router.
      </AdminEmptyState>
    );
  }
  return (
    <div className={`${PANEL} overflow-x-auto`}>
      <table className="min-w-full divide-y divide-gray-100" aria-label="Mirror tests">
        <thead>
          <tr>
            <th className={TABLE_HEAD_CELL}>Test</th>
            <th className={TABLE_HEAD_CELL}>Copies</th>
            <th className={TABLE_HEAD_CELL}>Status</th>
            <th className={TABLE_HEAD_CELL}>Today (UTC)</th>
            <th className={TABLE_HEAD_CELL}>Expires</th>
            <th className={`${TABLE_HEAD_CELL} text-right`}>Actions</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-gray-100">
          {tests.map((test) => {
            // Each action has its own key, so a save or a delete in flight never
            // reads as the row's stop or start.
            const stopping = savingKey === `stop:${test.test_id}`;
            const starting = savingKey === `start:${test.test_id}`;
            return (
              <tr key={test.test_id} className="align-top">
                <td className={TABLE_CELL}>
                  <div className="font-medium text-gray-900">{test.name}</div>
                  <code className="text-[11px] text-gray-500">{test.test_id}</code>
                  {test.notes ? (
                    <p
                      className="mt-0.5 max-w-xs truncate text-[11px] text-gray-500"
                      title={test.notes}
                    >
                      {test.notes}
                    </p>
                  ) : null}
                </td>
                <td className={TABLE_CELL}>
                  <div>
                    <span className="tabular-nums">{formatPercent(test.rate)}</span> of{' '}
                    <code className="text-[12px]">{test.source_model}</code>
                  </div>
                  <div className="text-[12px] text-gray-500">
                    to{' '}
                    <code className="text-[12px]">
                      {targetLabel(test.target, test.source_model)}
                    </code>
                  </div>
                  {test.warnings.length > 0 ? (
                    <div className="mt-1 flex flex-wrap gap-1">
                      {test.warnings.map((warning) => (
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
                  <StatusCell test={test} />
                </td>
                <td className={TABLE_CELL}>
                  <TodayCell test={test} />
                </td>
                <td className={`${TABLE_CELL} whitespace-nowrap`}>
                  {formatWhen(test.expires_at)}
                  {hasExpired(test) ? (
                    <div className="text-[11px] text-gray-500">passed</div>
                  ) : null}
                </td>
                <td className={`${TABLE_CELL} whitespace-nowrap text-right`}>
                  <button
                    type="button"
                    className={ROW_ACTION}
                    aria-pressed={resultsFor === test.test_id}
                    onClick={() => onResults(test)}
                  >
                    {resultsFor === test.test_id ? 'Hide results' : 'Results'}
                  </button>
                  <button
                    type="button"
                    className={ROW_ACTION}
                    disabled={busy}
                    onClick={() => onEdit(test)}
                  >
                    Edit
                  </button>
                  {test.state === 'running' ? (
                    <button
                      type="button"
                      className={ROW_ACTION}
                      disabled={busy}
                      onClick={() => onStop(test)}
                    >
                      {stopping ? 'Stopping…' : 'Stop'}
                    </button>
                  ) : (
                    <button
                      type="button"
                      className={ROW_ACTION}
                      disabled={busy}
                      onClick={() => onStart(test)}
                    >
                      {starting ? 'Starting…' : 'Start'}
                    </button>
                  )}
                  <button
                    type="button"
                    className={ROW_ACTION_DANGER}
                    disabled={busy}
                    onClick={() => onDelete(test)}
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

/** One test's comparison and samples, over one window. */
function TrafficMirrorResults({ test, onClose }: { test: TrafficMirrorTest; onClose: () => void }) {
  const [hours, setHours] = useState<TrafficMirrorSummaryHours>(24);
  return (
    <AdminSection
      title={`Results: ${test.name}`}
      description={
        <>
          The user&apos;s request against its copy to{' '}
          <code className="text-[12px]">{targetLabel(test.target, test.source_model)}</code>, over
          the samples of the window. A window never reaches back before the test was created.
        </>
      }
      actions={
        <>
          <div
            role="group"
            aria-label="Results window"
            className="inline-flex overflow-hidden rounded-lg border border-gray-200 bg-white"
          >
            {SUMMARY_WINDOW_OPTIONS.map((option) => (
              <button
                key={option.hours}
                type="button"
                aria-pressed={hours === option.hours}
                onClick={() => setHours(option.hours)}
                className={`px-3 py-1 text-[12px] font-medium transition ${
                  hours === option.hours
                    ? 'bg-gray-900 text-white'
                    : 'text-gray-600 hover:bg-gray-50'
                }`}
              >
                {option.label}
              </button>
            ))}
          </div>
          <button type="button" className={BUTTON_SECONDARY} onClick={onClose}>
            Close
          </button>
        </>
      }
    >
      <div className="space-y-6">
        <TrafficMirrorSummaryPanel testId={test.test_id} hours={hours} />
        <TrafficMirrorPairsPanel testId={test.test_id} hours={hours} />
      </div>
    </AdminSection>
  );
}
