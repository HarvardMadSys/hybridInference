'use client';

import Link from 'next/link';
import { useCallback, useEffect, useId, useRef, useState, type FormEvent } from 'react';

import {
  AdminEmptyState,
  AdminLoading,
  AdminNotice,
  AdminSection,
} from '@/components/features/admin/AdminPrimitives';
import {
  BUTTON_PRIMARY,
  BUTTON_SECONDARY,
  FIELD_HINT,
  FIELD_INVALID,
  GROUP_LABEL,
  FORM_LABEL,
  PANEL,
  PILL,
  ROW_ACTION,
  ROW_ACTION_DANGER,
  TABLE_CELL,
  COLUMN_HEAD_CELL,
  TEXT_FIELD,
} from '@/components/features/admin/adminStyles';
import { useNowSeconds } from '@/components/features/admin/batchHealthContext';
import { agoText, exactText } from '@/components/features/admin/batchHealthText';
import { LIVE_TONE_PILL, type LiveTone } from '@/components/features/admin/batchLiveState';
import { useConfirmAction } from '@/components/features/admin/confirm/useConfirmAction';
import {
  engineState,
  gpuLine,
  machineName,
  machineOn,
  machineState,
  readStatus,
  routeBatch,
  shownEngines,
  type EngineView,
  type GpuLine,
  type GpuView,
  type MachineState,
  type StatusView,
  WAITING_HELP,
} from '@/components/features/admin/labMachineState';
import { Switch } from '@/components/ui/Switch';
import {
  deleteLabMachine,
  getLabMachines,
  saveLabMachine,
  setLabMachinesEnabled,
  type LabMachine,
  type LabMachineProxySync,
  type LabMachines,
  type LabMachinesWriteResult,
} from '@/lib/api/batches';
import { getErrorMessage } from '@/lib/utils/errors';

/** How often the page reads the machines again while it is shown. */
export const LAB_REFRESH_MS = 15_000;

/** The longest label the gateway keeps. */
export const MAX_LABEL_LENGTH = 80;

/** The longest status URL the gateway keeps. */
export const MAX_STATUS_URL_LENGTH = 512;

const GLOBAL_SWITCH = 'Batch work on lab machines';

// ---------------------------------------------------------------------------
// Checks for what an administrator types; the gateway checks the same again.
// ---------------------------------------------------------------------------

type Checked = { ok: true; value: string | null } | { ok: false; error: string };

/** Empty is no label; otherwise at most `MAX_LABEL_LENGTH` characters. */
export function checkLabel(raw: string): Checked {
  const text = raw.trim();
  if (text === '') return { ok: true, value: null };
  if (text.length > MAX_LABEL_LENGTH) {
    return { ok: false, error: `Keep the label to ${MAX_LABEL_LENGTH} characters.` };
  }
  return { ok: true, value: text };
}

/** Empty is no status URL; otherwise a full http(s) address without a user name or password. */
export function checkStatusUrl(raw: string): Checked {
  const text = raw.trim();
  if (text === '') return { ok: true, value: null };
  if (text.length > MAX_STATUS_URL_LENGTH) {
    return { ok: false, error: `Keep the address to ${MAX_STATUS_URL_LENGTH} characters.` };
  }
  let url: URL;
  try {
    url = new URL(text);
  } catch {
    return { ok: false, error: 'Enter a full address that starts with http:// or https://.' };
  }
  if (url.protocol !== 'http:' && url.protocol !== 'https:') {
    return { ok: false, error: 'Enter a full address that starts with http:// or https://.' };
  }
  if (url.username || url.password) {
    return {
      ok: false,
      error: 'Leave the user name and password out: the gateway sends its local key.',
    };
  }
  return { ok: true, value: text };
}

// ---------------------------------------------------------------------------
// Parts
// ---------------------------------------------------------------------------

function StatePill({
  tone,
  title,
  children,
}: {
  tone: LiveTone;
  title?: string;
  children: string;
}) {
  return (
    <span className={`${PILL} ${LIVE_TONE_PILL[tone]}`} title={title}>
      {children}
    </span>
  );
}

/**
 * What the machine does now: a pill, one line, and where to look further; under
 * it, what waits for its models when the headline does not say it.
 */
function MachineHeadline({ id, state }: { id: string; state: MachineState }) {
  return (
    <>
      <div
        className="mt-1.5 flex flex-wrap items-center gap-x-2 gap-y-1"
        data-testid={`lab-state-${id}`}
      >
        <StatePill tone={state.tone} title={state.help}>
          {state.label}
        </StatePill>
        {state.detail && <span className="text-[12px] text-gray-600">{state.detail}</span>}
        {state.link && (
          <Link
            href={state.link.href}
            prefetch={false}
            title={state.help}
            className="text-[12px] font-medium text-gray-700 underline underline-offset-2 hover:text-gray-900"
          >
            {state.link.label} →
          </Link>
        )}
      </div>
      {state.waiting && (
        <p
          className="mt-1 text-[12px] text-gray-600"
          data-testid={`lab-waiting-${id}`}
          title={WAITING_HELP}
        >
          {state.waiting}
        </p>
      )}
    </>
  );
}

function RoutesTable({
  machine,
  globalOn,
  ready,
}: {
  machine: LabMachine;
  globalOn: boolean;
  ready: boolean;
}) {
  if (machine.routes.length === 0) {
    return (
      <p className="text-[12px] text-gray-500">
        No route names this machine: a catalog route names it in{' '}
        <code>route_metadata.lab_machine</code>.
      </p>
    );
  }
  const routes = [...machine.routes].sort(
    (a, b) => a.model_id.localeCompare(b.model_id) || a.route_id.localeCompare(b.route_id),
  );
  return (
    <div className={`${PANEL} relative overflow-x-auto`}>
      <table className="min-w-full divide-y divide-gray-200">
        <thead>
          <tr>
            <th className={COLUMN_HEAD_CELL}>Model</th>
            <th className={COLUMN_HEAD_CELL}>Route</th>
            <th className={COLUMN_HEAD_CELL}>Batch work</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-gray-100">
          {routes.map((route) => {
            const batch = routeBatch(route, machine, globalOn, ready);
            return (
              <tr
                key={`${route.model_id}\u0000${route.route_id}`}
                data-testid={`lab-route-${route.model_id}-${route.route_id}`}
              >
                <td className={`${TABLE_CELL} font-mono text-[12px] text-gray-900`}>
                  {route.model_id}
                </td>
                <td className={TABLE_CELL}>
                  <span className="font-mono text-[12px]">{route.route_id}</span>
                  {route.base_url && (
                    <span className="block break-all font-mono text-[11px] text-gray-500">
                      {route.base_url}
                    </span>
                  )}
                </td>
                <td className={TABLE_CELL}>
                  {batch.state === 'allowed' ? (
                    <span className={`${PILL} bg-emerald-50 text-emerald-700`}>Allowed</span>
                  ) : batch.state === 'refused' ? (
                    <>
                      <StatePill tone="neutral">Not allowed</StatePill>
                      <span className="mt-0.5 block text-[11px] text-gray-500">
                        {batch.reasons.join('; ')}
                      </span>
                    </>
                  ) : (
                    // The machine's headline says why it is off; the route adds nothing.
                    <span className="text-[12px] text-gray-500">Off with the machine</span>
                  )}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

function EnginesTable({ engines, now }: { engines: EngineView[]; now: number }) {
  const shown = shownEngines(engines);
  if (shown.length === 0) {
    return (
      <p className="text-[12px] text-gray-500">
        {engines.length
          ? 'The proxy lists no batch engine, and no interactive one is up.'
          : 'The proxy lists no engine.'}
      </p>
    );
  }
  return (
    <div className={`${PANEL} relative overflow-x-auto`}>
      <table className="min-w-full divide-y divide-gray-200">
        <thead>
          <tr>
            <th className={COLUMN_HEAD_CELL}>Model</th>
            <th className={COLUMN_HEAD_CELL}>State</th>
            <th className={`${COLUMN_HEAD_CELL} text-right`}>In flight</th>
            <th className={COLUMN_HEAD_CELL}>GPUs</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-gray-100">
          {shown.map((engine, index) => {
            const state = engineState(engine, now);
            return (
              <tr key={`${engine.model}\u0000${index}`} data-testid={`lab-engine-${engine.model}`}>
                <td className={TABLE_CELL}>
                  <span className="font-mono text-[12px] text-gray-900">{engine.model}</span>
                  {!engine.preemptible && (
                    <span
                      className="block text-[11px] text-gray-500"
                      title="Another service on the same proxy; it takes GPUs, but never batch work."
                    >
                      Interactive
                    </span>
                  )}
                </td>
                <td className={TABLE_CELL}>
                  <StatePill tone={state.tone} title={state.title}>
                    {state.label}
                  </StatePill>
                  {state.detail && (
                    <span className="mt-0.5 block text-[11px] text-amber-800">{state.detail}</span>
                  )}
                </td>
                <td className={`${TABLE_CELL} text-right tabular-nums`}>
                  {engine.inFlight === null ? '—' : engine.inFlight.toLocaleString('en-US')}
                </td>
                <td className={`${TABLE_CELL} tabular-nums`}>
                  {engine.gpus.length ? engine.gpus.join(', ') : '—'}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

const MEMORY_BAR: Record<GpuLine['use'], string> = {
  batch: 'bg-blue-400',
  interactive: 'bg-gray-400',
  taken: 'bg-amber-400',
  free: 'bg-gray-400',
};

function GpuList({ gpus, engines, now }: { gpus: GpuView[]; engines: EngineView[]; now: number }) {
  if (gpus.length === 0) {
    return <p className="text-[12px] text-gray-500">The proxy reports no GPU.</p>;
  }
  return (
    <ul className={`${PANEL} divide-y divide-gray-100`}>
      {gpus.map((gpu) => {
        const line = gpuLine(gpu, engines, now);
        return (
          <li
            key={gpu.index}
            data-testid={`lab-gpu-${gpu.index}`}
            className="flex flex-wrap items-center gap-x-3 gap-y-1 px-4 py-2 text-[13px]"
          >
            <span className="w-12 shrink-0 tabular-nums text-gray-500">GPU {gpu.index}</span>
            <span className="min-w-0 flex-1 text-gray-800" title={line.title}>
              {line.text}
            </span>
            {line.memory && (
              <span className="flex items-center gap-2 whitespace-nowrap text-[12px] tabular-nums text-gray-500">
                {line.share !== null && (
                  <span
                    aria-hidden="true"
                    className="inline-block h-1.5 w-16 overflow-hidden rounded-full bg-gray-100"
                  >
                    <span
                      className={`block h-full ${MEMORY_BAR[line.use]}`}
                      style={{ width: `${Math.round(line.share * 100)}%` }}
                    />
                  </span>
                )}
                {line.memory}
              </span>
            )}
          </li>
        );
      })}
    </ul>
  );
}

/** The proxy's engines and GPUs; a status problem only where the headline did not say it. */
function LiveStatus({
  machine,
  status,
  on,
  ready,
  headlineSaysStatus,
  now,
}: {
  machine: LabMachine;
  status: StatusView | null;
  on: boolean;
  ready: boolean;
  headlineSaysStatus: boolean;
  now: number;
}) {
  if (!status) {
    if (headlineSaysStatus) return null;
    if (machine.status_error) {
      return (
        <p className="text-[12px] text-amber-800">
          Could not read its proxy&apos;s status: {machine.status_error}
        </p>
      );
    }
    if (machine.status !== null && machine.status !== undefined) {
      return (
        <p className="text-[12px] text-amber-800">
          Its proxy answered with a status this page cannot read.
        </p>
      );
    }
    // No status URL, or none sent: the Status URL line already shows which.
    return null;
  }
  return (
    <div className="space-y-3">
      {ready && !on && status.preemptibleEnabled === true && (
        <AdminNotice tone="warning" role="status">
          Its proxy still accepts batch engines although batch work is off here. The gateway sends
          it no batch requests, and a batch engine there stops once it is idle.
        </AdminNotice>
      )}
      <div className="grid gap-4 xl:grid-cols-2">
        <div>
          <h4 className={`${GROUP_LABEL} mb-1.5`}>Engines</h4>
          <EnginesTable engines={status.engines} now={now} />
        </div>
        <div>
          <h4 className={`${GROUP_LABEL} mb-1.5`}>GPUs</h4>
          <GpuList gpus={status.gpus} engines={status.engines} now={now} />
        </div>
      </div>
    </div>
  );
}

/** The label and status URL of a machine, edited in place. */
function MachineEditor({
  machine,
  busy,
  blocked,
  onSave,
  onCancel,
}: {
  machine: LabMachine;
  busy: boolean;
  /** Saving is refused: the gateway could not read the stored settings. */
  blocked: boolean;
  /** Saves the settings; resolves to the failure's message, or null once saved. */
  onSave: (label: string | null, statusUrl: string | null) => Promise<string | null>;
  onCancel: () => void;
}) {
  const id = useId();
  const [label, setLabel] = useState(machine.label ?? '');
  const [statusUrl, setStatusUrl] = useState(machine.status_url ?? '');
  const [error, setError] = useState<string | null>(null);
  const labelCheck = checkLabel(label);
  const urlCheck = checkStatusUrl(statusUrl);
  const valid = labelCheck.ok && urlCheck.ok;

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (!labelCheck.ok || !urlCheck.ok || busy || blocked) return;
    setError(await onSave(labelCheck.value, urlCheck.value));
  };

  return (
    <form
      onSubmit={(event) => void submit(event)}
      className="space-y-3 rounded-lg border border-gray-200 bg-gray-50/60 p-3"
      aria-label={`Settings of ${machine.id}`}
    >
      <div>
        <label htmlFor={`${id}-label`} className={FORM_LABEL}>
          Label
        </label>
        <input
          id={`${id}-label`}
          value={label}
          onChange={(event) => setLabel(event.target.value)}
          disabled={busy}
          placeholder={machine.id}
          aria-invalid={!labelCheck.ok || undefined}
          className={`${TEXT_FIELD} ${labelCheck.ok ? '' : FIELD_INVALID}`}
        />
        {labelCheck.ok ? (
          <p className={FIELD_HINT}>What this page calls the machine, such as its GPUs.</p>
        ) : (
          <p className="mt-1 text-[11px] text-red-600" role="alert">
            {labelCheck.error}
          </p>
        )}
      </div>
      <div>
        <label htmlFor={`${id}-url`} className={FORM_LABEL}>
          Status URL
        </label>
        <input
          id={`${id}-url`}
          value={statusUrl}
          onChange={(event) => setStatusUrl(event.target.value)}
          disabled={busy}
          spellCheck={false}
          autoComplete="off"
          placeholder="http://host.docker.internal:8006/admin/status"
          aria-invalid={!urlCheck.ok || undefined}
          className={`${TEXT_FIELD} font-mono ${urlCheck.ok ? '' : FIELD_INVALID}`}
        />
        {urlCheck.ok ? (
          <p
            className={FIELD_HINT}
            title="The gateway reads it with its local key, and tells /admin/preemptible at the same address when batch work on the machine starts or stops."
          >
            The proxy&apos;s <code>/admin/status</code> as the gateway reaches it; empty for no live
            status.
          </p>
        ) : (
          <p className="mt-1 text-[11px] text-red-600" role="alert">
            {urlCheck.error}
          </p>
        )}
      </div>
      {!machine.configured && !blocked && (
        <p className="text-[12px] text-gray-600">It stays off until you switch it on.</p>
      )}
      {blocked && (
        <p className="text-[12px] text-amber-800" role="status">
          Saving waits until the gateway can read the stored settings: a save now would replace
          them.
        </p>
      )}
      {error && <AdminNotice tone="error">{error}</AdminNotice>}
      <div className="flex justify-end gap-2">
        <button type="button" className={BUTTON_SECONDARY} disabled={busy} onClick={onCancel}>
          Cancel
        </button>
        <button
          type="submit"
          className={BUTTON_PRIMARY}
          disabled={busy || blocked || !valid}
          aria-busy={busy || undefined}
        >
          Save
        </button>
      </div>
    </form>
  );
}

function MachinePanel({
  machine,
  globalOn,
  ready,
  now,
  busy,
  editing,
  onToggle,
  onEdit,
  onCancelEdit,
  onSave,
  onForget,
}: {
  machine: LabMachine;
  globalOn: boolean;
  /** Whether the gateway read the stored settings; until it has, nothing here is written. */
  ready: boolean;
  now: number;
  busy: boolean;
  editing: boolean;
  onToggle: () => void;
  onEdit: () => void;
  onCancelEdit: () => void;
  onSave: (label: string | null, statusUrl: string | null) => Promise<string | null>;
  onForget: () => void;
}) {
  const headingId = `${useId()}-machine`;
  const switchedOn = machine.configured && machine.enabled;
  // Before the settings are read, every machine arrives blank, and a write
  // built from that would replace what is stored.
  const locked = busy || !ready;
  const state = machineState(machine, globalOn, ready, now);
  const status =
    machine.status !== null && machine.status !== undefined ? readStatus(machine.status) : null;
  return (
    <section
      aria-labelledby={headingId}
      className={`${PANEL} space-y-4 p-4`}
      data-testid={`lab-machine-${machine.id}`}
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <h3 id={headingId} className="text-[14px] font-semibold text-gray-900">
              {machineName(machine)}
            </h3>
            {machine.label && (
              <span className="font-mono text-[12px] text-gray-500">{machine.id}</span>
            )}
          </div>
          <MachineHeadline id={machine.id} state={state} />
          {machine.configured &&
            !editing &&
            (machine.status_url ? (
              <p
                className="mt-1 break-all font-mono text-[11px] text-gray-500"
                title="Status URL: its proxy's /admin/status as the gateway reaches it"
              >
                {machine.status_url}
              </p>
            ) : (
              <p className="mt-1 text-[11px] text-gray-500">No status URL</p>
            ))}
        </div>
        <div className="flex shrink-0 flex-wrap items-center gap-2">
          {!editing && (
            <button type="button" className={ROW_ACTION} disabled={locked} onClick={onEdit}>
              {machine.configured ? 'Edit' : 'Configure'}
            </button>
          )}
          {machine.configured && (
            <button
              type="button"
              className={ROW_ACTION_DANGER}
              disabled={locked}
              onClick={onForget}
            >
              Forget settings
            </button>
          )}
          {/* The switch is the permission; with every lab machine off it is kept
              but does nothing until they are on again. */}
          <span
            className={`ml-1 text-[12px] ${ready && !globalOn ? 'text-gray-400' : 'text-gray-600'}`}
            title={
              ready && !globalOn
                ? 'Off for all machines: this switch applies once batch work on lab machines is on.'
                : undefined
            }
          >
            {ready && !globalOn ? 'Batch work (overridden)' : 'Batch work'}
          </span>
          <Switch
            checked={switchedOn}
            aria-label={`Batch work on ${machine.id}`}
            disabled={locked}
            onCheckedChange={onToggle}
          />
        </div>
      </div>

      {editing && (
        <MachineEditor
          machine={machine}
          busy={busy}
          blocked={!ready}
          onSave={onSave}
          onCancel={onCancelEdit}
        />
      )}

      <LiveStatus
        machine={machine}
        status={status}
        on={machineOn(machine, globalOn)}
        ready={ready}
        headlineSaysStatus={state.kind === 'no_status'}
        now={now}
      />
      <div>
        <h4 className={`${GROUP_LABEL} mb-1.5`}>Routes</h4>
        <RoutesTable machine={machine} globalOn={globalOn} ready={ready} />
      </div>
    </section>
  );
}

function SyncFailures({
  failures,
  onDismiss,
}: {
  failures: LabMachineProxySync[];
  onDismiss: () => void;
}) {
  return (
    <AdminNotice tone="warning" role="status" onDismiss={onDismiss}>
      <p>Saved, but the gateway could not tell every proxy about the change:</p>
      <ul className="my-1 list-disc pl-5">
        {failures.map((failure) => (
          <li key={failure.machine}>
            <span className="font-mono">{failure.machine}</span>:{' '}
            {failure.error || 'no reason given'}
          </li>
        ))}
      </ul>
      <p>
        Routing already follows the switch. A proxy that missed a stop keeps its batch engines until
        they are idle; one that missed a start keeps refusing them.
      </p>
    </AdminNotice>
  );
}

/**
 * Admin → Batches → Lab machines: lab GPUs that serve batch requests only,
 * whose batch engines stop when their owners need them. A global switch and one per machine decide
 * whether they may take batch work; each machine's headline says what it does
 * now and what waits for its models, then its engines, GPUs and routes. Reads
 * the machines again every 15 seconds while the page is shown.
 */
export function LabMachinesTab() {
  const writes = useConfirmAction();
  const [data, setData] = useState<LabMachines | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [writeError, setWriteError] = useState<string | null>(null);
  const [syncFailures, setSyncFailures] = useState<LabMachineProxySync[]>([]);
  const [editing, setEditing] = useState<string | null>(null);
  const [refreshedAt, setRefreshedAt] = useState<number | null>(null);
  const now = useNowSeconds();
  const generation = useRef(0);

  const load = useCallback(async () => {
    const mine = ++generation.current;
    setLoading(true);
    try {
      const next = await getLabMachines();
      if (mine !== generation.current) return;
      setData(next);
      setError(null);
      setRefreshedAt(Date.now() / 1000);
    } catch (err) {
      if (mine === generation.current) setError(getErrorMessage(err));
    } finally {
      if (mine === generation.current) setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
    const timer = setInterval(() => {
      if (document.visibilityState !== 'hidden') void load();
    }, LAB_REFRESH_MS);
    return () => {
      clearInterval(timer);
      // An answer arriving after the page is gone is dropped.
      generation.current += 1;
    };
  }, [load]);

  /** After a write: keep what could not reach a proxy, then read the machines again. */
  const afterWrite = async (result: LabMachinesWriteResult | null | undefined) => {
    const sync = Array.isArray(result?.proxy_sync) ? result.proxy_sync : [];
    setSyncFailures(sync.filter((entry) => !entry.ok));
    await load();
  };

  /** A write made by the click, without a confirmation; its failure shows above the machines. */
  const writeNow = async (run: () => Promise<void>) => {
    setWriteError(null);
    setWriteError(await writes.perform({ run }));
  };

  const toggleGlobal = () => {
    if (!data?.ready) return;
    const next = !data.enabled;
    const run = async () => afterWrite(await setLabMachinesEnabled(next));
    if (next) {
      void writeNow(run);
      return;
    }
    setWriteError(null);
    writes.request({
      title: 'Stop batch work on every lab machine?',
      body: (
        <>
          <p>
            The gateway stops sending batch requests to lab machines at once, and tells each
            machine&apos;s proxy to stop its batch engines. The batch requests they were running go
            back to the queue without counting as failures; they run on their models&apos; other
            batch routes, or wait until lab machines are on again.
          </p>
          <p>Interactive requests never use lab machines, so they are not affected.</p>
        </>
      ),
      confirmLabel: 'Turn off',
      busyLabel: 'Turning off…',
      cancelLabel: 'Keep running',
      tone: 'danger',
      run,
    });
  };

  const toggleMachine = (machine: LabMachine) => {
    if (!data?.ready) return;
    const next = !(machine.configured && machine.enabled);
    const run = async () =>
      afterWrite(
        await saveLabMachine(machine.id, {
          enabled: next,
          label: machine.label,
          status_url: machine.status_url,
        }),
      );
    if (next) {
      void writeNow(run);
      return;
    }
    setWriteError(null);
    writes.request({
      title: `Stop batch work on ${machineName(machine)}?`,
      body: (
        <>
          <p>
            The gateway stops sending batch requests to{' '}
            <span className="font-mono">{machine.id}</span> at once
            {machine.status_url ? ', and tells its proxy to stop its batch engines' : ''}. The batch
            requests running there go back to the queue without counting as failures; they run on
            their models&apos; other batch routes, or wait until the machine is on again.
          </p>
          {!machine.status_url && (
            <p>
              It has no status URL, so its proxy is not told: a batch engine there stops once it is
              idle.
            </p>
          )}
        </>
      ),
      confirmLabel: 'Turn off',
      busyLabel: 'Turning off…',
      cancelLabel: 'Keep running',
      tone: 'danger',
      run,
    });
  };

  const saveSettings = async (
    machine: LabMachine,
    label: string | null,
    statusUrl: string | null,
  ): Promise<string | null> => {
    if (!data?.ready) return 'The gateway could not read the stored settings; save once it can.';
    setWriteError(null);
    let saved = false;
    const failure = await writes.perform({
      run: async () => {
        // Configuring a machine leaves it off: it is switched on separately.
        await afterWrite(
          await saveLabMachine(machine.id, {
            enabled: machine.configured && machine.enabled,
            label,
            status_url: statusUrl,
          }),
        );
        saved = true;
      },
    });
    if (saved) setEditing(null);
    return failure;
  };

  const forgetMachine = (machine: LabMachine) => {
    if (!data?.ready) return;
    setWriteError(null);
    writes.request({
      title: `Forget the settings of ${machineName(machine)}?`,
      body: (
        <>
          <p>
            The gateway forgets the label and status URL of{' '}
            <span className="font-mono">{machine.id}</span> and turns it off: if it runs batch work,
            that stops as when it is switched off.
          </p>
          <p>The machine stays listed here, as not configured, while any route names it.</p>
        </>
      ),
      confirmLabel: 'Forget settings',
      busyLabel: 'Forgetting…',
      tone: 'danger',
      run: async () => {
        await afterWrite(await deleteLabMachine(machine.id));
        setEditing((current) => (current === machine.id ? null : current));
      },
    });
  };

  const refresh = (
    <div className="flex items-center gap-2">
      {refreshedAt !== null && (
        <span className="text-[11px] text-gray-500" title={exactText(refreshedAt)}>
          Updated {agoText(refreshedAt, now)}
        </span>
      )}
      <button
        type="button"
        className={BUTTON_SECONDARY}
        disabled={loading}
        aria-busy={loading || undefined}
        onClick={() => void load()}
      >
        Refresh
      </button>
    </div>
  );

  const description = (
    <>
      Lab GPUs that serve batch requests only. A batch engine there stops as soon as a lab member or
      an interactive model needs its GPUs, and its requests go back to the queue without counting as
      failures.
    </>
  );

  if (!data) {
    return (
      <AdminSection title="Lab machines" description={description} actions={refresh}>
        {error ? (
          <AdminNotice tone="error">{error}</AdminNotice>
        ) : (
          <AdminLoading label="Loading the lab machines" />
        )}
      </AdminSection>
    );
  }

  const machines = [...data.machines].sort((a, b) => a.id.localeCompare(b.id));

  return (
    <AdminSection title="Lab machines" description={description} actions={refresh}>
      <div className="space-y-4">
        {error && (
          <AdminNotice tone="error">
            Could not refresh ({error}); showing the earlier state.
          </AdminNotice>
        )}
        {!data.ready && (
          <AdminNotice tone="warning" role="status">
            The gateway could not read the lab machine settings, so every lab machine counts as off
            and changes wait until it can. The switches below are not the stored ones.
          </AdminNotice>
        )}
        {writeError && (
          <AdminNotice tone="error" onDismiss={() => setWriteError(null)}>
            {writeError}
          </AdminNotice>
        )}
        {syncFailures.length > 0 && (
          <SyncFailures failures={syncFailures} onDismiss={() => setSyncFailures([])} />
        )}

        <div className={`${PANEL} flex items-center justify-between gap-4 p-4`}>
          <div className="min-w-0">
            <p className="text-[13px] font-medium text-gray-900">
              {GLOBAL_SWITCH}:{' '}
              <span className={data.enabled ? 'text-emerald-700' : 'text-gray-600'}>
                {data.enabled ? 'On' : 'Off'}
              </span>
            </p>
            <p className="mt-0.5 text-[12px] text-gray-500">
              {data.enabled
                ? 'Each machine switched on below may take batch work.'
                : 'No lab machine takes batch work, whatever its own switch.'}
            </p>
          </div>
          <Switch
            checked={data.enabled}
            aria-label={GLOBAL_SWITCH}
            disabled={writes.busy || !data.ready}
            onCheckedChange={toggleGlobal}
          />
        </div>

        {machines.length === 0 ? (
          <AdminEmptyState title="No lab machine">
            A machine shows here once a route in the model catalog names it in{' '}
            <code>route_metadata.lab_machine</code>. Lab routes serve batch requests only, and only
            for models routed with the fixed strategy.
          </AdminEmptyState>
        ) : (
          machines.map((machine) => (
            <MachinePanel
              key={machine.id}
              machine={machine}
              globalOn={data.enabled}
              ready={data.ready}
              now={now}
              busy={writes.busy}
              editing={editing === machine.id}
              onToggle={() => toggleMachine(machine)}
              onEdit={() => setEditing(machine.id)}
              onCancelEdit={() => setEditing(null)}
              onSave={(label, statusUrl) => saveSettings(machine, label, statusUrl)}
              onForget={() => forgetMachine(machine)}
            />
          ))
        )}
      </div>
      {writes.dialog}
    </AdminSection>
  );
}
