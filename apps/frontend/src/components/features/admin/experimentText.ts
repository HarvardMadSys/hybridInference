/**
 * Labels and number formats shared by the Experiments tab: the experiments
 * table, the editor, the results, the summary and the samples. The gateway's
 * codes are kept as they are in the API (`docs/operator/experiments.md`); a
 * code this file does not know is shown as sent, so a newer gateway never
 * shows a blank.
 */

import type {
  Experiment,
  ExperimentOutcomeFilter,
  ExperimentSummaryHours,
  ExperimentSurface,
  ExperimentTarget,
  ExperimentVariant,
} from '@/lib/api/admin';

/** Why an experiment runs nothing in shadow now. */
export const INACTIVE_REASON_LABELS: Record<string, string> = {
  stopped: 'Stopped',
  expired: 'Expired',
  experiments_disabled: 'Experiments are off',
  variant_unavailable: 'Variant unavailable',
  snapshot_stale: 'Not reloaded',
};

/** What each inactive reason means, for a hover title. */
export const INACTIVE_REASON_TITLES: Record<string, string> = {
  stopped: 'The experiment is saved stopped.',
  expired: 'The experiment ran past its expiry; edit it to run it again.',
  experiments_disabled: 'Experiments are switched off for every experiment.',
  variant_unavailable: 'The variant cannot run shadows now; the row says why.',
  snapshot_stale:
    'This gateway process has not read the experiments for a minute, so it runs no shadows until it does.',
};

/** What each kind of variant changes, as the console names it. */
export const KIND_LABELS: Record<string, string> = {
  engine: 'Engine',
  prompt: 'Prompt',
};

/** Where a prompt variant puts its text in a part of the prompt. */
export const PROMPT_PLACE_LABELS: Record<string, string> = {
  start: 'at the start',
  end: 'at the end',
};

/** The APIs an experiment may copy requests from, as the console names them. */
export const SURFACE_LABELS: Record<string, string> = {
  chat: 'Chat completions',
  completions: 'Completions',
  messages: 'Messages',
  responses: 'Responses',
};

/** Why a router target cannot take Messages requests. */
export const ROUTER_TAKES_NO_MESSAGES =
  'A router target takes no Messages requests: the Messages API sends each request to one route, without a router.';

/** The paths behind each API, for a hint. */
export const SURFACE_PATHS: Record<ExperimentSurface, string> = {
  chat: '/v1/chat/completions',
  completions: '/completion',
  messages: '/v1/messages',
  responses: '/v1/responses',
};

/** The warnings an experiment's variant carries: a short label and what it means. */
export const WARNING_TEXT: Record<string, { label: string; detail: string }> = {
  new_upstream: {
    label: 'New upstream',
    detail: 'The target reaches a host the source model never uses.',
  },
  staging_target: {
    label: 'Staging',
    detail:
      "The target is a staging gateway, which keeps what it receives under its own account, beyond this deployment's account erasure.",
  },
  text_not_stored: {
    label: 'Text not stored',
    detail:
      'The experiment asks to keep text, but this deployment does not store full content, so only lengths and hashes are kept.',
  },
  circuit_open: {
    label: 'Circuit open',
    detail: "The target's circuit breaker is open: its recent requests failed.",
  },
  unpriced_target: {
    label: 'No price',
    detail: 'The target has no price, so its shadows cost nothing toward the daily budget.',
  },
};

/**
 * The writes an isolation guard stopped, by kind. Each is a fault in how a
 * shadow is wired, to report: none should ever happen.
 */
export const ISOLATION_BREACH_LABELS: Record<string, string> = {
  api_log: 'request log row',
  spend: 'spend',
  shared_spend: 'shared spend',
  response_save: 'stored response',
  rejection: 'rejection row',
};

/** Why a sample was not run in shadow. */
export const DECLINE_REASON_LABELS: Record<string, string> = {
  global_cap: 'Global in-flight cap',
  experiment_cap: "Experiment's in-flight cap",
  target_cap: "Target's in-flight cap",
  backoff: 'Target backing off',
  daily_budget: 'Daily budget reached',
  daily_requests: 'Daily request cap reached',
  target_unavailable: 'Target unavailable',
  capability: 'Target lacks a capability',
  rerouted: 'Small call rerouted',
  prompt_not_editable: 'No place for the prompt change',
};

/** What to change about a decline reason whose label does not say it. */
export const DECLINE_REASON_HINTS: Record<string, string> = {
  global_cap:
    'All experiments together reached the limit. Change it in Experiments, under All experiments: "Shadows at once, per process".',
};

/** How a shadow ended. */
export const SHADOW_STATUS_LABELS: Record<string, string> = {
  ok: 'OK',
  error: 'Error',
  timeout: 'Timeout',
  no_capacity: 'No capacity',
  not_sent: 'Not sent',
  cancelled: 'Cancelled',
};

/** What the samples list can be narrowed to, in menu order. */
export const OUTCOME_FILTER_OPTIONS: ReadonlyArray<{
  value: ExperimentOutcomeFilter;
  label: string;
}> = [
  { value: 'all', label: 'All samples' },
  { value: 'both_ok', label: 'Both succeeded' },
  { value: 'shadow_failed', label: 'Shadow failed' },
  { value: 'primary_failed', label: "User's request failed" },
  { value: 'both_failed', label: 'Both failed' },
  { value: 'answers_differ', label: 'Answers differ' },
  { value: 'declined', label: 'Declined' },
  { value: 'aborted', label: 'Aborted or cancelled' },
  { value: 'incomplete', label: 'Incomplete' },
];

/** The summary windows, as the window control names them. */
export const SUMMARY_WINDOW_OPTIONS: ReadonlyArray<{
  hours: ExperimentSummaryHours;
  label: string;
}> = [
  { hours: 1, label: '1h' },
  { hours: 6, label: '6h' },
  { hours: 24, label: '24h' },
  { hours: 168, label: '7d' },
  { hours: 720, label: '30d' },
];

/** A label, or the code itself when this release does not know it. */
export function labelOf(labels: Record<string, string>, code: string | null | undefined): string {
  if (!code) return '—';
  return labels[code] ?? code;
}

/** Where an engine variant sends its shadows, in words. */
export function targetLabel(target: ExperimentTarget, sourceModel: string): string {
  if (target.mode === 'router') return `${target.model} (its router)`;
  if (target.route_id === null) return `${target.model} (weighted pick)`;
  return target.model === sourceModel ? target.route_id : `${target.model} · ${target.route_id}`;
}

/**
 * Where a variant sends its shadows, in words. A prompt variant's change to
 * the prompt is {@link promptChanges}.
 */
export function variantLabel(variant: ExperimentVariant, sourceModel: string): string {
  if (variant.kind === 'engine' || variant.kind === 'prompt') {
    return targetLabel(variant.target, sourceModel);
  }
  // A kind this release does not know: name it as sent.
  return labelOf(KIND_LABELS, (variant as { kind: string }).kind);
}

/** One part of the prompt a prompt variant adds to: which, where in it, and the text. */
export interface PromptChange {
  part: string;
  place: string;
  text: string;
}

/** What a prompt variant adds to its shadows' prompt, system prompt first; nothing for another kind. */
export function promptChanges(variant: ExperimentVariant): PromptChange[] {
  if (variant.kind !== 'prompt') return [];
  const changes: PromptChange[] = [];
  if (variant.system) {
    changes.push({
      part: 'System prompt',
      place: labelOf(PROMPT_PLACE_LABELS, variant.system.at),
      text: variant.system.text,
    });
  }
  if (variant.user) {
    changes.push({
      part: 'User message',
      place: labelOf(PROMPT_PLACE_LABELS, variant.user.at),
      text: variant.user.text,
    });
  }
  return changes;
}

/** The APIs an experiment copies, in words, in the order `every` lists them. */
export function surfacesLabel(surfaces: readonly string[], every: readonly string[]): string {
  if (surfaces.length === 0) return '—';
  if (every.every((surface) => surfaces.includes(surface))) return 'Every API';
  const ordered = [
    ...every.filter((surface) => surfaces.includes(surface)),
    ...surfaces.filter((surface) => !every.includes(surface)),
  ];
  return ordered.map((surface) => labelOf(SURFACE_LABELS, surface)).join(', ');
}

/** A share in [0, 1] as a percentage, with as many decimals as it needs. */
export function formatPercent(rate: number | null | undefined, digits?: number): string {
  if (rate === null || rate === undefined || !Number.isFinite(rate)) return '—';
  const pct = rate * 100;
  if (digits !== undefined) return `${pct.toFixed(digits)}%`;
  if (pct === 0) return '0%';
  if (Math.abs(pct) < 0.1) return `${pct.toPrecision(1)}%`;
  return `${Number(pct.toFixed(Math.abs(pct) < 10 ? 2 : 1))}%`;
}

/** A difference in percentage points, signed. */
export function formatPoints(delta: number | null | undefined): string {
  if (delta === null || delta === undefined || !Number.isFinite(delta)) return '—';
  const points = delta * 100;
  return `${points > 0 ? '+' : ''}${points.toFixed(1)} pp`;
}

export function formatCount(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—';
  return Math.round(value).toLocaleString('en-US');
}

/** Milliseconds, rounded, or seconds once they run long. */
export function formatMs(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—';
  if (Math.abs(value) >= 10_000) return `${(value / 1000).toFixed(1)} s`;
  return `${Math.round(value).toLocaleString('en-US')} ms`;
}

/** Output speed in tokens a second: one decimal below 100, whole from there. */
export function formatTps(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—';
  return Math.abs(value) >= 100
    ? `${Math.round(value).toLocaleString('en-US')} tok/s`
    : `${value.toFixed(1)} tok/s`;
}

/** US dollars, with the precision a per-request cost needs. */
export function formatUsd(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—';
  const abs = Math.abs(value);
  const digits = abs === 0 ? 2 : abs < 0.01 ? 6 : abs < 1 ? 4 : 2;
  return `${value < 0 ? '-' : ''}$${abs.toFixed(digits)}`;
}

/** The unit each compared measurement is shown in. */
export const METRIC_TEXT: ReadonlyArray<{
  key: string;
  label: string;
  format: (value: number | null | undefined) => string;
}> = [
  { key: 'latency_ms', label: 'Latency', format: formatMs },
  { key: 'ttft_ms', label: 'Time to first token', format: formatMs },
  { key: 'decode_tps', label: 'Throughput (streams of 2 s or more)', format: formatTps },
  { key: 'completion_tokens', label: 'Completion tokens', format: formatCount },
  { key: 'response_chars', label: 'Answer length (chars)', format: formatCount },
  { key: 'cost_usd', label: 'Cost', format: formatUsd },
];

/** A signed difference in a measurement's own unit. */
export function formatSigned(
  value: number | null | undefined,
  format: (value: number | null | undefined) => string,
): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—';
  if (value === 0) return format(0);
  return `${value > 0 ? '+' : '−'}${format(Math.abs(value))}`;
}

/** A 95% confidence interval in a measurement's unit, or a dash without one. */
export function formatInterval(
  low: number | null | undefined,
  high: number | null | undefined,
  format: (value: number | null | undefined) => string,
): string {
  if (low === null || low === undefined || high === null || high === undefined) return '—';
  return `${formatSigned(low, format)} to ${formatSigned(high, format)}`;
}

/** A date and time in the viewer's zone, short. */
export function formatWhen(iso: string | null | undefined): string {
  if (!iso) return '—';
  const at = new Date(iso);
  if (Number.isNaN(at.getTime())) return iso;
  return at.toLocaleString('en-US', {
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  });
}

/** Whether an experiment's expiry has passed. */
export function hasExpired(experiment: Pick<Experiment, 'expires_at'>, now = Date.now()): boolean {
  return new Date(experiment.expires_at).getTime() <= now;
}
