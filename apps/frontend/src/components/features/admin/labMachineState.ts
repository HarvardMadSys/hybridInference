/**
 * What a lab machine is doing now, in plain words, for Admin → Batches → Lab
 * machines: one headline per machine, each route's permission, each engine's
 * state and one line per GPU. Pure: times are epoch seconds, and the time to
 * measure against is passed in.
 *
 * The headline answers "what does it do now" from the proxy's status and the
 * batch counts; whether it may take batch work is the switches' job, so the
 * machine-wide reasons are said once, in the headline, and a route lists only
 * what is its own.
 */

import {
  agoText,
  countText,
  exactText,
  forText,
} from '@/components/features/admin/batchHealthText';
import type { LiveLink, LiveTone } from '@/components/features/admin/batchLiveState';
import { BATCH_MODELS_PATH } from '@/components/features/admin/batchRoutes';
import type { LabMachine, LabMachineBatch, LabMachineRoute } from '@/lib/api/batches';

// -- the proxy's status -----------------------------------------------------------
// Read field by field: another host sent it, so a field of the wrong type is
// dropped rather than shown, and nothing else it sent is shown.

export interface GpuView {
  index: number;
  usedMib: number | null;
  totalMib: number | null;
  foreign: number | null;
  held: boolean;
  cleanSince: number | null;
}

export interface EngineView {
  model: string;
  preemptible: boolean;
  state: string;
  gpus: number[];
  inFlight: number | null;
  preempted: { reason: string; at: number | null } | null;
}

export interface StatusView {
  preemptibleEnabled: boolean | null;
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
      preempted,
    },
  ];
}

/** The fields of a proxy status this page shows; null when it is not an object at all. */
export function readStatus(raw: unknown): StatusView | null {
  if (!isRecord(raw)) return null;
  return {
    preemptibleEnabled:
      typeof raw.preemptible_enabled === 'boolean' ? raw.preemptible_enabled : null,
    gpus: Array.isArray(raw.gpus) ? raw.gpus.flatMap(readGpu) : [],
    engines: Array.isArray(raw.backends) ? raw.backends.flatMap(readEngine) : [],
  };
}

// -- words --------------------------------------------------------------------------

const n = (value: number) => value.toLocaleString('en-US');

const capitalized = (text: string) => text.charAt(0).toUpperCase() + text.slice(1);

export function machineName(machine: LabMachine): string {
  return machine.label || machine.id;
}

/** Whether batch work runs on the machine: both switches on, and settings saved for it. */
export function machineOn(machine: LabMachine, globalOn: boolean): boolean {
  return globalOn && machine.configured && machine.enabled;
}

/**
 * Why the proxy stopped a batch engine, as the end of a sentence. The proxy is
 * not in this repository and sends its own words, so they are matched by
 * keyword; an unknown reason stays as it came.
 */
export function preemptReasonText(reason: string): string {
  const key = reason.toLowerCase();
  if (key.includes('interactive')) return 'an interactive model needed its GPUs';
  if (key.includes('foreign')) return 'another process started on its GPUs';
  if (key.includes('hold') || key.includes('held')) return 'a lab member held its GPUs';
  if (key.includes('disabled')) return 'batch work was switched off';
  return reason.replace(/_/g, ' ');
}

/** "Gave its GPUs back 10 min ago: another process started on its GPUs". */
function preemptionText(preempted: { reason: string; at: number | null }, now: number): string {
  const when = preempted.at !== null ? ` ${agoText(preempted.at, now)}` : '';
  return `Gave its GPUs back${when}: ${preemptReasonText(preempted.reason)}`;
}

// -- a route ------------------------------------------------------------------------

/** Why the gateway refuses a route when no switch and no stored choice explains it. */
export const NOT_FIXED_STRATEGY =
  'its model is not routed with the fixed strategy, the only one under which lab routes take batch work';

export interface RouteBatch {
  /**
   * `allowed`; `refused` for a reason of the route's own (`reasons`); `machine_off`
   * when only the machine's state keeps it off, which its headline already says.
   */
  state: 'allowed' | 'refused' | 'machine_off';
  reasons: string[];
}

/** Whether batch work may use a route, with only the reasons that are the route's own. */
export function routeBatch(
  route: LabMachineRoute,
  machine: LabMachine,
  globalOn: boolean,
  ready: boolean,
): RouteBatch {
  if (route.batch_allowed) return { state: 'allowed', reasons: [] };
  const reasons: string[] = [];
  if (route.batch_choice === false) reasons.push('batch work is stopped on it under Routing');
  // With the machine on and nothing else against it, the gateway refuses the
  // route for its model's strategy; with the machine off it cannot tell.
  if (reasons.length === 0 && ready && machineOn(machine, globalOn)) {
    reasons.push(NOT_FIXED_STRATEGY);
  }
  return reasons.length ? { state: 'refused', reasons } : { state: 'machine_off', reasons };
}

// -- an engine ----------------------------------------------------------------------

export interface EngineState {
  /** "Ready", "Starting", "Stopped", or the proxy's own word for another state. */
  label: string;
  tone: LiveTone;
  /** "Gave its GPUs back 10 min ago: …", only while it is stopped. */
  detail?: string;
  /** The proxy's own words, for a title. */
  title: string;
}

const ENGINE_STATE: Record<string, { label: string; tone: LiveTone }> = {
  ready: { label: 'Ready', tone: 'running' },
  starting: { label: 'Starting', tone: 'waiting' },
  stopped: { label: 'Stopped', tone: 'neutral' },
};

/** An engine's state in words; a preemption shows only while it keeps the engine stopped. */
export function engineState(engine: EngineView, now: number): EngineState {
  const known = ENGINE_STATE[engine.state];
  const preempted = engine.state === 'stopped' && engine.preempted ? engine.preempted : null;
  return {
    label: known?.label ?? engine.state,
    tone: known?.tone ?? 'neutral',
    detail: preempted ? preemptionText(preempted, now) : undefined,
    title: preempted
      ? `${engine.state}; preempted: ${preempted.reason}${preempted.at !== null ? ` at ${exactText(preempted.at)}` : ''}`
      : engine.state,
  };
}

/**
 * The engines worth a row: every batch engine, and the interactive ones that
 * are up, since those take GPUs; a stopped interactive engine changes nothing here.
 */
export function shownEngines(engines: EngineView[]): EngineView[] {
  return engines.filter((engine) => engine.preemptible || engine.state !== 'stopped');
}

// -- a GPU --------------------------------------------------------------------------

export interface GpuLine {
  index: number;
  /** "Batch engine alia-40b", "Held by a lab member · used by 2 other processes", "Free for 20 min". */
  text: string;
  /** Who has it, for the colour of its memory bar. */
  use: 'batch' | 'interactive' | 'taken' | 'free';
  /** "38 of 80 GiB"; null when the proxy sent no memory. */
  memory: string | null;
  /** Used memory as a share of the total, 0 to 1; null without both. */
  share: number | null;
  title?: string;
}

/** Whole GiB: "0", "38". */
function gib(mib: number): string {
  return n(Math.round(mib / 1024));
}

/** Who uses a GPU, in one line: its engines that are up, a lab member's hold, other processes. */
export function gpuLine(gpu: GpuView, engines: EngineView[], now: number): GpuLine {
  const parts: string[] = [];
  let use: GpuLine['use'] = 'free';
  for (const engine of engines) {
    if (engine.state === 'stopped' || !engine.gpus.includes(gpu.index)) continue;
    const starting = engine.state === 'starting' ? ', starting' : '';
    if (engine.preemptible) {
      parts.push(`batch engine ${engine.model}${starting}`);
      use = 'batch';
    } else {
      parts.push(`interactive model ${engine.model}${starting}`);
      if (use === 'free') use = 'interactive';
    }
  }
  if (gpu.held) parts.push('held by a lab member');
  if (gpu.foreign !== null && gpu.foreign > 0) {
    parts.push(
      gpu.foreign === 1 ? 'used by another process' : `used by ${n(gpu.foreign)} other processes`,
    );
  }
  // A hold or another process is what makes a batch engine give its GPUs back.
  if (gpu.held || (gpu.foreign ?? 0) > 0) use = 'taken';

  let text: string;
  let title: string | undefined;
  if (parts.length) {
    text = capitalized(parts.join(' · '));
  } else if (gpu.cleanSince !== null) {
    text = `Free ${forText(gpu.cleanSince, now)}`;
    title = `No other process and no hold since ${exactText(gpu.cleanSince)}`;
  } else {
    text = 'Free';
  }

  let memory: string | null = null;
  if (gpu.totalMib !== null) memory = `${gib(gpu.usedMib ?? 0)} of ${gib(gpu.totalMib)} GiB`;
  else if (gpu.usedMib !== null) memory = `${gib(gpu.usedMib)} GiB used`;
  const share =
    gpu.usedMib !== null && gpu.totalMib !== null && gpu.totalMib > 0
      ? Math.min(1, Math.max(0, gpu.usedMib / gpu.totalMib))
      : null;
  return { index: gpu.index, text, use, memory, share, title };
}

// -- the machine ----------------------------------------------------------------------

export type MachineStateKind =
  | 'unread'
  | 'all_off'
  | 'not_configured'
  | 'off'
  | 'no_status'
  | 'refusing'
  | 'running'
  | 'starting'
  | 'no_route'
  | 'idle'
  | 'preempted'
  | 'not_running';

export interface MachineState {
  kind: MachineStateKind;
  /** The pill: "Running 12 batch requests". */
  label: string;
  /** One line beside the pill. */
  detail?: string;
  /** How it works, for a title. */
  help?: string;
  tone: LiveTone;
  link?: LiveLink;
  /**
   * The line under the headline: "4,603 batch requests wait for qwen4-35b-a3b (on
   * all its routes)"; absent when none waits or the headline already says it.
   */
  waiting?: string;
}

/**
 * The batch counts of the models the machine serves: those of its routes that
 * take batch work, or would once the machine is on. A route refused for a
 * reason of its own is left out, since its model's requests never come here.
 */
function servedBatch(machine: LabMachine, globalOn: boolean, ready: boolean): LabMachineBatch[] {
  const served = new Set(
    machine.routes
      .filter((route) => routeBatch(route, machine, globalOn, ready).state !== 'refused')
      .map((route) => route.model_id),
  );
  return machine.batch
    .filter((model) => served.has(model.model_id))
    .sort((a, b) => a.model_id.localeCompare(b.model_id));
}

/**
 * Batch requests waiting for the models the machine serves, on every route of
 * those models; null when one of them could not be counted.
 */
export function waitingForMachine(
  machine: LabMachine,
  globalOn: boolean,
  ready: boolean,
): number | null {
  let total = 0;
  for (const model of servedBatch(machine, globalOn, ready)) {
    if (typeof model.queued !== 'number') return null;
    total += model.queued;
  }
  return total;
}

/**
 * The batch requests waiting for the models the machine serves, in one line:
 * "4,603 batch requests wait for qwen4-35b-a3b (on all its routes)", or
 * "55,000 batch requests wait for alia-40b, 30 for sarvam (on all their routes)".
 * They are counted on every route of each model, so the same number shows on
 * every machine that serves it; `scope` says so in the line. Null when none
 * waits and every count was read.
 */
export function waitingText(
  machine: LabMachine,
  globalOn: boolean,
  ready: boolean,
  scope = true,
): string | null {
  const models = servedBatch(machine, globalOn, ready);
  const counted = models.flatMap((model) =>
    typeof model.queued === 'number' && model.queued > 0
      ? [{ id: model.model_id, queued: model.queued }]
      : [],
  );
  const uncounted = models
    .filter((model) => typeof model.queued !== 'number')
    .map((model) => model.model_id);
  const parts: string[] = [];
  if (counted.length) {
    const [first, ...rest] = counted;
    const others = rest.map((model) => `, ${n(model.queued)} for ${model.id}`).join('');
    const routes = scope ? ` (on all ${counted.length === 1 ? 'its' : 'their'} routes)` : '';
    parts.push(
      `${countText(first.queued, 'batch request waits', 'batch requests wait')} for ${first.id}${others}${routes}`,
    );
  }
  if (uncounted.length) {
    parts.push(
      `the gateway could not count the batch requests waiting for ${uncounted.join(', ')} just now`,
    );
  }
  return parts.length ? capitalized(parts.join('; ')) : null;
}

/** What the waiting counts are, for a title. */
export const WAITING_HELP =
  'Counted on every route of these models, so the same number shows on every machine that serves them.';

/** The states whose detail is the waiting line, which then does not show again under them. */
const SAYS_WAITING: ReadonlySet<MachineStateKind> = new Set(['all_off', 'off', 'not_running']);

const PREEMPT_HELP =
  'A batch engine stops at once when a lab member or an interactive model needs its GPUs. The requests it ran go back to the queue without counting as failures, and it starts again once the GPUs are free.';

/**
 * What the machine does now, first fit wins: the switches that keep it off,
 * then what its proxy reports (refusing, running, starting), then whether any
 * batch request waits for it. A machine switched off says what waits for its
 * models (why the Batches tab shows them waiting for lab machines); otherwise
 * that goes in `waiting`, under the headline.
 */
export function machineState(
  machine: LabMachine,
  globalOn: boolean,
  ready: boolean,
  now: number,
): MachineState {
  const state = doingNow(machine, globalOn, ready, now);
  if (SAYS_WAITING.has(state.kind)) return state;
  const waiting = waitingText(machine, globalOn, ready);
  return waiting ? { ...state, waiting } : state;
}

/** Off by a switch, and why its models' requests wait if any do. */
function switchedOff(
  kind: 'all_off' | 'off',
  label: string,
  machine: LabMachine,
  globalOn: boolean,
  ready: boolean,
): MachineState {
  const waiting = waitingText(machine, globalOn, ready, false);
  return waiting
    ? { kind, label, detail: waiting, help: WAITING_HELP, tone: 'neutral' }
    : { kind, label, tone: 'neutral' };
}

function doingNow(
  machine: LabMachine,
  globalOn: boolean,
  ready: boolean,
  now: number,
): MachineState {
  if (!ready) {
    return {
      kind: 'unread',
      label: 'Settings not read',
      help: 'The gateway could not read the stored settings, so the machine counts as off until it can.',
      tone: 'waiting',
    };
  }
  if (!globalOn) return switchedOff('all_off', 'Off for all machines', machine, globalOn, ready);
  if (!machine.configured) {
    return {
      kind: 'not_configured',
      label: 'Not configured',
      detail: 'Routes name it, but the gateway has no settings for it, so it takes no batch work',
      tone: 'neutral',
    };
  }
  if (!machine.enabled) return switchedOff('off', 'Off', machine, globalOn, ready);

  if (machine.status_error) {
    return {
      kind: 'no_status',
      label: 'Status unavailable',
      detail: `Could not read its proxy's status: ${machine.status_error}`,
      tone: 'blocked',
    };
  }
  if (machine.status === null || machine.status === undefined) {
    return {
      kind: 'no_status',
      label: 'Status unavailable',
      detail: machine.status_url
        ? 'Its proxy sent no status'
        : 'It has no status URL, so what it runs is not shown',
      tone: 'neutral',
    };
  }
  const status = readStatus(machine.status);
  if (!status) {
    return {
      kind: 'no_status',
      label: 'Status unavailable',
      detail: 'Its proxy answered with a status this page cannot read',
      tone: 'blocked',
    };
  }

  if (status.preemptibleEnabled === false) {
    return {
      kind: 'refusing',
      label: 'Refusing batch work',
      detail:
        'Its proxy refuses batch engines, so batch requests sent to it go back to the queue. Switch the machine off and on to tell it again',
      tone: 'blocked',
    };
  }
  const batchEngines = status.engines.filter((engine) => engine.preemptible);
  const running = batchEngines.filter((engine) => (engine.inFlight ?? 0) > 0);
  if (running.length) {
    const total = running.reduce((sum, engine) => sum + (engine.inFlight ?? 0), 0);
    return {
      kind: 'running',
      label: `Running ${countText(total, 'batch request', 'batch requests')}`,
      detail: `for ${
        running.length === 1
          ? running[0].model
          : running.map((engine) => `${engine.model} ${n(engine.inFlight ?? 0)}`).join(', ')
      }`,
      tone: 'running',
    };
  }
  const starting = batchEngines.find((engine) => engine.state === 'starting');
  if (starting) {
    return {
      kind: 'starting',
      label: 'Starting its engine',
      detail: `${starting.model} is loading; batch requests for it wait until it is ready, without failing`,
      tone: 'waiting',
    };
  }
  if (!machine.routes.some((route) => route.batch_allowed)) {
    return machine.routes.length === 0
      ? {
          kind: 'no_route',
          label: 'No route',
          detail: 'No catalog route names this machine',
          tone: 'neutral',
        }
      : {
          kind: 'no_route',
          label: 'No route takes batch work',
          detail: 'Its routes below say why',
          tone: 'blocked',
        };
  }
  if (waitingForMachine(machine, globalOn, ready) === 0) {
    return {
      kind: 'idle',
      label: 'Idle',
      detail: 'No batch request waits for its models',
      tone: 'neutral',
    };
  }
  const preempted = batchEngines
    .filter((engine) => engine.state === 'stopped' && engine.preempted)
    .sort((a, b) => (b.preempted?.at ?? -Infinity) - (a.preempted?.at ?? -Infinity))[0];
  if (preempted?.preempted) {
    const at = preempted.preempted.at;
    return {
      kind: 'preempted',
      label: 'Gave its GPUs back',
      detail: `${at !== null ? `Preempted ${agoText(at, now)}` : 'Preempted'}: ${preemptReasonText(preempted.preempted.reason)}`,
      help: PREEMPT_HELP,
      tone: 'waiting',
    };
  }
  return {
    kind: 'not_running',
    label: 'No batch request running',
    detail: waitingText(machine, globalOn, ready) ?? undefined,
    help: `Models says why a model’s requests have not started. ${WAITING_HELP}`,
    tone: 'waiting',
    link: { href: BATCH_MODELS_PATH, label: 'Models' },
  };
}
