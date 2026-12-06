'use client';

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
  FIELD_LABEL,
  FORM_LABEL,
  PANEL,
  PILL,
  ROW_ACTION,
  ROW_ACTION_DANGER,
  TABLE_CELL,
  TABLE_HEAD_CELL,
  TEXT_FIELD,
} from '@/components/features/admin/adminStyles';
import { agoText, clockText, exactText } from '@/components/features/admin/batchHealthText';
import { useConfirmAction } from '@/components/features/admin/confirm/useConfirmAction';
import {
  deleteLabMachine,
  getLabMachines,
  saveLabMachine,
  setLabMachinesEnabled,
  type LabMachine,
  type LabMachineProxySync,
  type LabMachineRoute,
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

const GLOBAL_SWITCH = 'Use lab machines for batch work';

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
// The proxy's status, read field by field: another host sent it, so a field of
// the wrong type is dropped rather than shown, and nothing else it sent is shown.
// ---------------------------------------------------------------------------

interface GpuView {
  index: number;
  usedMib: number | null;
  totalMib: number | null;
  foreign: number | null;
  held: boolean;
  cleanSince: number | null;
}

interface EngineView {
  model: string;
  preemptible: boolean;
  state: string;
  gpus: number[];
  inFlight: number | null;
  lastActivity: number | null;
  preempted: { reason: string; at: number | null } | null;
}

interface StatusView {
  proxy: string | null;
  preemptibleEnabled: boolean | null;
  time: number | null;
  gpus: GpuView[];
  engines: EngineView[];
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function numberOf(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function textOf(value: unknown): string | null {
  return typeof value === 'string' && value !== '' ? value : null;
}

/** Epoch seconds from ISO 8601 text or epoch seconds; null from anything else. */
function epochOf(value: unknown): number | null {
  const seconds = numberOf(value);
  if (seconds !== null) return seconds;
  const text = textOf(value);
  if (text === null) return null;
  const ms = Date.parse(text);
  return Number.isNaN(ms) ? null : ms / 1000;
}

function readGpu(raw: unknown): GpuView[] {
  if (!isRecord(raw)) return [];
  const index = numberOf(raw.index);
  if (index === null) return [];
  return [
    {
      index,
      usedMib: numberOf(raw.memory_used_mib),
      totalMib: numberOf(raw.memory_total_mib),
      foreign: numberOf(raw.foreign_processes),
      held: raw.held === true,
      cleanSince: epochOf(raw.clean_since),
    },
  ];
}

function readEngine(raw: unknown): EngineView[] {
  if (!isRecord(raw)) return [];
  const model = textOf(raw.model);
  if (model === null) return [];
  const preempted = isRecord(raw.preempted)
    ? { reason: textOf(raw.preempted.reason) ?? 'unknown', at: epochOf(raw.preempted.at) }
    : null;
  return [
    {
      model,
      preemptible: raw.preemptible === true,
      state: textOf(raw.state) ?? 'unknown',
      gpus: Array.isArray(raw.gpus)
        ? raw.gpus.filter((gpu): gpu is number => numberOf(gpu) !== null)
        : [],
      inFlight: numberOf(raw.in_flight),
      lastActivity: epochOf(raw.last_activity),
      preempted,
    },
  ];
}

/** The fields of a proxy status this page shows; null when it is not an object at all. */
export function readStatus(raw: unknown): StatusView | null {
  if (!isRecord(raw)) return null;
  return {
    proxy: textOf(raw.proxy),
    preemptibleEnabled:
      typeof raw.preemptible_enabled === 'boolean' ? raw.preemptible_enabled : null,
    time: epochOf(raw.time),
    gpus: Array.isArray(raw.gpus) ? raw.gpus.flatMap(readGpu) : [],
    engines: Array.isArray(raw.backends) ? raw.backends.flatMap(readEngine) : [],
  };
}

// ---------------------------------------------------------------------------
// Words
// ---------------------------------------------------------------------------

function count(value: number, one: string, many: string): string {
  return `${value.toLocaleString('en-US')} ${value === 1 ? one : many}`;
}

function machineName(machine: LabMachine): string {
  return machine.label || machine.id;
}

/** Whether batch work runs on the machine: both switches on, and settings saved for it. */
function machineOn(machine: LabMachine, globalOn: boolean): boolean {
  return globalOn && machine.configured && machine.enabled;
}

const TONE = {
  on: 'bg-emerald-50 text-emerald-700 ring-emerald-600/20',
  busy: 'bg-blue-50 text-blue-700 ring-blue-600/20',
  warn: 'bg-amber-50 text-amber-800 ring-amber-600/20',
  off: 'bg-gray-100 text-gray-600 ring-gray-500/20',
} as const;

function Pill({
  tone,
  title,
  children,
}: {
  tone: keyof typeof TONE;
  title?: string;
  children: string;
}) {
  return (
    <span className={`${PILL} ring-1 ring-inset ${TONE[tone]}`} title={title}>
      {children}
    </span>
  );
}

const UNREAD_SETTINGS = 'the gateway could not read the lab machine settings';

function MachineStatePill({
  machine,
  globalOn,
  ready,
}: {
  machine: LabMachine;
  globalOn: boolean;
  ready: boolean;
}) {
  if (!ready) {
    return (
      <Pill
        tone="warn"
        title="The gateway could not read the stored settings, so the machine counts as off until it can."
      >
        Settings not read
      </Pill>
    );
  }
  if (!machine.configured) {
    return (
      <Pill
        tone="warn"
        title="Routes name this machine, but the gateway has no settings for it: it takes no batch work."
      >
        Not configured
      </Pill>
    );
  }
  if (!machine.enabled) return <Pill tone="off">Off</Pill>;
  if (!globalOn) {
    return (
      <Pill tone="warn" title="Its own switch is on, but lab machines are off for batch work.">
        On, lab machines off
      </Pill>
    );
  }
  return <Pill tone="on">Taking batch work</Pill>;
}

/** Why the gateway refuses a route when no switch and no stored choice explains it. */
const NOT_FIXED_STRATEGY =
  'its model is not routed with the fixed strategy, the only one under which lab routes take batch work';

/** Whether batch work may use a route, and if not, every reason it may not. */
function routeBatch(
  route: LabMachineRoute,
  machine: LabMachine,
  globalOn: boolean,
  ready: boolean,
): { allowed: boolean; reasons: string[] } {
  if (route.batch_allowed) return { allowed: true, reasons: [] };
  const reasons: string[] = [];
  if (!ready) {
    // The switches shown are a blank stand-in, so they explain nothing.
    reasons.push(UNREAD_SETTINGS);
  } else {
    if (!globalOn) reasons.push('lab machines are off');
    if (!machine.configured) reasons.push('the machine is not configured');
    else if (!machine.enabled) reasons.push('the machine is off');
  }
  if (route.batch_choice === false) reasons.push('batch work is stopped on it under Routing');
  // Everything above allows it, so the gateway refuses it for its model's strategy.
  if (reasons.length === 0) reasons.push(NOT_FIXED_STRATEGY);
  return { allowed: false, reasons };
}

const ENGINE_TONE: Record<string, keyof typeof TONE> = {
  ready: 'on',
  starting: 'busy',
  stopped: 'off',
};

/** Why the proxy stopped a batch engine, in words; an unknown reason as it came. */
function preemptReasonText(reason: string): string {
  const key = reason.toLowerCase();
  if (key.includes('interactive')) return 'An interactive model needed its GPUs';
  if (key.includes('foreign')) return 'Another process started on its GPUs';
  if (key.includes('hold') || key.includes('held')) return 'A lab member held its GPUs';
  if (key.includes('disabled')) return 'Batch work was switched off';
  return reason.replace(/_/g, ' ');
}

function gib(mib: number): string {
  return (mib / 1024).toFixed(mib >= 10 * 1024 ? 0 : 1);
}

function memoryText(gpu: GpuView): string {
  if (gpu.usedMib === null && gpu.totalMib === null) return '—';
  if (gpu.totalMib === null) return `${gib(gpu.usedMib ?? 0)} GiB used`;
  return `${gib(gpu.usedMib ?? 0)} / ${gib(gpu.totalMib)} GiB`;
}

// ---------------------------------------------------------------------------
// Parts
// ---------------------------------------------------------------------------

function Switch({
  checked,
  label,
  disabled,
  onClick,
}: {
  checked: boolean;
  label: string;
  disabled: boolean;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      aria-label={label}
      disabled={disabled}
      onClick={onClick}
      className={`relative inline-flex h-6 w-11 shrink-0 cursor-pointer rounded-full border-2 border-transparent transition-colors duration-200 ease-in-out focus:outline-none focus:ring-2 focus:ring-gray-400 focus:ring-offset-2 disabled:cursor-not-allowed disabled:opacity-40 ${
        checked ? 'bg-gray-900' : 'bg-gray-200'
      }`}
    >
      <span
        className={`pointer-events-none inline-block h-5 w-5 transform rounded-full bg-white shadow ring-0 transition duration-200 ease-in-out ${
          checked ? 'translate-x-5' : 'translate-x-0'
        }`}
      />
    </button>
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
            <th className={TABLE_HEAD_CELL}>Model</th>
            <th className={TABLE_HEAD_CELL}>Route</th>
            <th className={TABLE_HEAD_CELL}>Batch work</th>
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
                  {batch.allowed ? (
                    <Pill tone="on">Allowed</Pill>
                  ) : (
                    <>
                      <Pill tone="off">Not allowed</Pill>
                      {batch.reasons.length > 0 && (
                        <span className="mt-0.5 block text-[11px] text-gray-500">
                          {batch.reasons.join('; ')}
                        </span>
                      )}
                    </>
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

/** A batch count, or a dash when the gateway could not count. */
function BatchCount({ value }: { value: number | null | undefined }) {
  if (typeof value !== 'number') {
    return (
      <span className="text-gray-400" title="The gateway could not count them.">
        —
      </span>
    );
  }
  return <>{value.toLocaleString('en-US')}</>;
}

function BatchTable({ machine }: { machine: LabMachine }) {
  if (machine.batch.length === 0) {
    return <p className="text-[12px] text-gray-500">No batch request is queued or running.</p>;
  }
  const models = [...machine.batch].sort((a, b) => a.model_id.localeCompare(b.model_id));
  const uncounted = models.some(
    (model) => typeof model.queued !== 'number' || typeof model.running !== 'number',
  );
  return (
    <div className="space-y-1.5">
      {uncounted && (
        <p className="text-[12px] text-gray-500">
          The gateway could not count the batch requests just now.
        </p>
      )}
      <div className={`${PANEL} relative overflow-x-auto`}>
        <table className="min-w-full divide-y divide-gray-200">
          <thead>
            <tr>
              <th className={TABLE_HEAD_CELL}>Model</th>
              <th className={`${TABLE_HEAD_CELL} text-right`}>Queued</th>
              <th className={`${TABLE_HEAD_CELL} text-right`}>Running</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-gray-100">
            {models.map((model) => (
              <tr key={model.model_id} data-testid={`lab-batch-${model.model_id}`}>
                <td className={`${TABLE_CELL} font-mono text-[12px] text-gray-900`}>
                  {model.model_id}
                </td>
                <td className={`${TABLE_CELL} text-right tabular-nums`}>
                  <BatchCount value={model.queued} />
                </td>
                <td className={`${TABLE_CELL} text-right tabular-nums`}>
                  <BatchCount value={model.running} />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

function EnginesTable({ engines, now }: { engines: EngineView[]; now: number }) {
  if (engines.length === 0) {
    return <p className="text-[12px] text-gray-500">The proxy lists no engine.</p>;
  }
  return (
    <div className={`${PANEL} relative overflow-x-auto`}>
      <table className="min-w-full divide-y divide-gray-200">
        <thead>
          <tr>
            <th className={TABLE_HEAD_CELL}>Engine</th>
            <th className={TABLE_HEAD_CELL}>State</th>
            <th className={TABLE_HEAD_CELL}>GPUs</th>
            <th className={`${TABLE_HEAD_CELL} text-right`}>In flight</th>
            <th className={TABLE_HEAD_CELL}>Preempted</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-gray-100">
          {engines.map((engine, index) => (
            <tr key={`${engine.model}\u0000${index}`} data-testid={`lab-engine-${engine.model}`}>
              <td className={TABLE_CELL}>
                <span className="font-mono text-[12px] text-gray-900">{engine.model}</span>
                <span className="block text-[11px] text-gray-500">
                  {engine.preemptible ? 'Batch, preemptible' : 'Interactive'}
                </span>
              </td>
              <td className={`${TABLE_CELL} whitespace-nowrap`}>
                <Pill tone={ENGINE_TONE[engine.state] ?? 'warn'}>{engine.state}</Pill>
                {engine.lastActivity !== null && (
                  <span
                    className="block text-[11px] text-gray-500"
                    title={exactText(engine.lastActivity)}
                  >
                    active {agoText(engine.lastActivity, now)}
                  </span>
                )}
              </td>
              <td className={`${TABLE_CELL} tabular-nums`}>
                {engine.gpus.length ? engine.gpus.join(', ') : '—'}
              </td>
              <td className={`${TABLE_CELL} text-right tabular-nums`}>
                {engine.inFlight === null ? '—' : engine.inFlight.toLocaleString('en-US')}
              </td>
              <td className={TABLE_CELL}>
                {engine.preempted ? (
                  <>
                    <span className="text-amber-800" title={engine.preempted.reason}>
                      {preemptReasonText(engine.preempted.reason)}
                    </span>
                    {engine.preempted.at !== null && (
                      <span
                        className="block text-[11px] text-gray-500"
                        title={exactText(engine.preempted.at)}
                      >
                        {agoText(engine.preempted.at, now)}
                      </span>
                    )}
                  </>
                ) : (
                  <span className="text-gray-400">—</span>
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function GpusTable({ gpus, now }: { gpus: GpuView[]; now: number }) {
  if (gpus.length === 0) {
    return <p className="text-[12px] text-gray-500">The proxy reports no GPU.</p>;
  }
  return (
    <div className={`${PANEL} relative overflow-x-auto`}>
      <table className="min-w-full divide-y divide-gray-200">
        <thead>
          <tr>
            <th className={TABLE_HEAD_CELL}>GPU</th>
            <th className={TABLE_HEAD_CELL}>Memory</th>
            <th className={TABLE_HEAD_CELL}>Other processes</th>
            <th className={TABLE_HEAD_CELL}>Hold</th>
            <th className={TABLE_HEAD_CELL}>Clean</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-gray-100">
          {gpus.map((gpu) => (
            <tr key={gpu.index} data-testid={`lab-gpu-${gpu.index}`}>
              <td className={`${TABLE_CELL} tabular-nums`}>{gpu.index}</td>
              <td className={`${TABLE_CELL} whitespace-nowrap tabular-nums`}>{memoryText(gpu)}</td>
              <td className={TABLE_CELL}>
                {gpu.foreign === null ? (
                  <span className="text-gray-400">—</span>
                ) : gpu.foreign > 0 ? (
                  <span className="font-medium text-amber-800">
                    {count(gpu.foreign, 'process', 'processes')}
                  </span>
                ) : (
                  'None'
                )}
              </td>
              <td className={TABLE_CELL}>
                {gpu.held ? (
                  <Pill tone="warn" title="A lab member's hold file keeps batch engines off it.">
                    Held
                  </Pill>
                ) : (
                  <span className="text-gray-400">—</span>
                )}
              </td>
              <td className={`${TABLE_CELL} whitespace-nowrap`}>
                {gpu.cleanSince !== null ? (
                  <span title={`No other process and no hold since ${exactText(gpu.cleanSince)}`}>
                    since {agoText(gpu.cleanSince, now)}
                  </span>
                ) : (
                  <span className="text-gray-400">—</span>
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function LiveStatus({
  machine,
  globalOn,
  now,
}: {
  machine: LabMachine;
  globalOn: boolean;
  now: number;
}) {
  if (machine.status_error) {
    return (
      <AdminNotice tone="error">
        Could not read the proxy&apos;s status: {machine.status_error}
      </AdminNotice>
    );
  }
  if (machine.status === null || machine.status === undefined) {
    return (
      <p className="text-[12px] text-gray-500">
        {machine.status_url
          ? 'The proxy sent no status.'
          : 'No status URL: set one to see the proxy’s engines and GPUs here.'}
      </p>
    );
  }
  const status = readStatus(machine.status);
  if (!status) {
    return (
      <AdminNotice tone="error">
        The proxy answered with a status this page cannot read.
      </AdminNotice>
    );
  }
  const on = machineOn(machine, globalOn);
  const mismatch = status.preemptibleEnabled !== null && status.preemptibleEnabled !== on;
  return (
    <div className="space-y-3">
      <p className="text-[12px] text-gray-500">
        {status.proxy ? (
          <>
            Proxy <span className="font-mono text-gray-700">{status.proxy}</span>
          </>
        ) : (
          'The proxy'
        )}
        {status.time !== null && (
          <span title={exactText(status.time)}>, as of {clockText(status.time)}</span>
        )}
        {status.preemptibleEnabled !== null &&
          (status.preemptibleEnabled
            ? '. It starts batch engines.'
            : '. It refuses to start batch engines.')}
      </p>
      {mismatch && (
        <AdminNotice tone="warning" role="status">
          {on
            ? 'The proxy refuses batch engines although batch work is on for this machine here, so the batch requests sent to it go back to the queue. Switching the machine off and on again tells the proxy again.'
            : 'The proxy still accepts batch engines although batch work is off for this machine here. The gateway sends it no batch requests, and an idle batch engine stops after the proxy’s idle timeout.'}
        </AdminNotice>
      )}
      <div>
        <h5 className={`${FIELD_LABEL} mb-1.5`}>Engines</h5>
        <EnginesTable engines={status.engines} now={now} />
      </div>
      <div>
        <h5 className={`${FIELD_LABEL} mb-1.5`}>GPUs</h5>
        <GpusTable gpus={status.gpus} now={now} />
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
          <p className={FIELD_HINT}>
            The machine proxy&apos;s <code>/admin/status</code>, as the gateway reaches it. The
            gateway reads it with its local key, and tells <code>/admin/preemptible</code> on the
            same address when batch work on the machine starts or stops. Empty: no live status, and
            the proxy is not told.
          </p>
        ) : (
          <p className="mt-1 text-[11px] text-red-600" role="alert">
            {urlCheck.error}
          </p>
        )}
      </div>
      {!machine.configured && !blocked && (
        <p className="text-[12px] text-gray-600">The machine stays off until you switch it on.</p>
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
          {machine.configured ? 'Save' : 'Configure'}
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
  onRemove,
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
  onRemove: () => void;
}) {
  const headingId = `${useId()}-machine`;
  const switchedOn = machine.configured && machine.enabled;
  // Before the settings are read, every machine arrives blank, and a write
  // built from that would replace what is stored.
  const locked = busy || !ready;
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
            <MachineStatePill machine={machine} globalOn={globalOn} ready={ready} />
          </div>
          {ready && !machine.configured && (
            <p className="mt-1 max-w-3xl text-[12px] text-gray-500">
              Routes name this machine, but the gateway has no settings for it, so it takes no batch
              work. Configure it to give it a label and a status URL.
            </p>
          )}
          {machine.configured && !editing && (
            <p className="mt-1 break-all text-[12px] text-gray-500">
              Status URL:{' '}
              {machine.status_url ? (
                <span className="font-mono text-gray-700">{machine.status_url}</span>
              ) : (
                'none'
              )}
            </p>
          )}
        </div>
        <div className="flex shrink-0 items-center gap-2">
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
              onClick={onRemove}
            >
              Remove
            </button>
          )}
          <Switch
            checked={switchedOn}
            label={`Batch work on ${machine.id}`}
            disabled={locked}
            onClick={onToggle}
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

      <div>
        <h4 className={`${FIELD_LABEL} mb-1.5`}>Routes</h4>
        <RoutesTable machine={machine} globalOn={globalOn} ready={ready} />
      </div>
      <div>
        <h4 className={`${FIELD_LABEL} mb-1.5`}>Batch requests for these models, on any route</h4>
        <BatchTable machine={machine} />
      </div>
      <div>
        <h4 className={`${FIELD_LABEL} mb-1.5`}>Live status</h4>
        <LiveStatus machine={machine} globalOn={globalOn} now={now} />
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
        The gateway&apos;s routing already follows the switch. A proxy that missed a stop keeps its
        batch engines until its idle timeout stops them; one that missed a start keeps refusing
        them, and batch requests sent to it go back to the queue.
      </p>
    </AdminNotice>
  );
}

/**
 * Admin → Batches → Lab machines: lab GPUs that serve batch requests only and
 * give their GPUs back on demand. A global switch and one per machine decide
 * whether they run batch work; each machine shows its routes, the batch
 * requests of its models and its proxy's live engines and GPUs. Reads the
 * machines again every 15 seconds while the page is shown.
 */
export function LabMachinesTab() {
  const writes = useConfirmAction();
  const [data, setData] = useState<LabMachines | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [writeError, setWriteError] = useState<string | null>(null);
  const [syncFailures, setSyncFailures] = useState<LabMachineProxySync[]>([]);
  const [editing, setEditing] = useState<string | null>(null);
  const [now, setNow] = useState(() => Date.now() / 1000);
  const generation = useRef(0);

  const load = useCallback(async () => {
    const mine = ++generation.current;
    setLoading(true);
    try {
      const next = await getLabMachines();
      if (mine !== generation.current) return;
      setData(next);
      setError(null);
    } catch (err) {
      if (mine === generation.current) setError(getErrorMessage(err));
    } finally {
      if (mine === generation.current) {
        setLoading(false);
        setNow(Date.now() / 1000);
      }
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
              It has no status URL, so its proxy is not told: a batch engine there stops after the
              proxy&apos;s idle timeout.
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

  const removeMachine = (machine: LabMachine) => {
    if (!data?.ready) return;
    setWriteError(null);
    writes.request({
      title: `Remove the settings of ${machineName(machine)}?`,
      body: (
        <>
          <p>
            The gateway forgets the label and status URL of{' '}
            <span className="font-mono">{machine.id}</span> and turns it off: if it runs batch work,
            that stops as when it is switched off.
          </p>
          <p>
            Routes that name it stay; while any does, it shows here as not configured until it is
            configured again.
          </p>
        </>
      ),
      confirmLabel: 'Remove',
      busyLabel: 'Removing…',
      tone: 'danger',
      run: async () => {
        await afterWrite(await deleteLabMachine(machine.id));
        setEditing((current) => (current === machine.id ? null : current));
      },
    });
  };

  const refresh = (
    <div className="flex items-center gap-2">
      {data && (
        <span className="text-[11px] text-gray-500" title={exactText(now)}>
          As of {clockText(now)}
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
      Lab GPUs that serve batch requests only. A batch engine there gives its GPUs back at once to
      interactive models on the same proxy and to lab members&apos; own jobs, and the batch requests
      it was running go back to the queue without counting as failures. Interactive requests never
      use a lab route. Refreshes every 15 seconds.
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
            until it can. The switches and settings below are not the stored ones, so changes wait
            until it can read them; this page checks again every 15 seconds.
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

        <div className={`${PANEL} flex items-start justify-between gap-4 p-4`}>
          <div className="min-w-0">
            <p className="text-[13px] font-medium text-gray-900">{GLOBAL_SWITCH}</p>
            <p className="mt-0.5 text-[12px] text-gray-500">
              {data.enabled
                ? 'On: each machine switched on below takes batch work.'
                : 'Off: no lab machine takes batch work, whatever its own switch.'}
            </p>
          </div>
          <Switch
            checked={data.enabled}
            label={GLOBAL_SWITCH}
            disabled={writes.busy || !data.ready}
            onClick={toggleGlobal}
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
              onRemove={() => removeMachine(machine)}
            />
          ))
        )}
      </div>
      {writes.dialog}
    </AdminSection>
  );
}
