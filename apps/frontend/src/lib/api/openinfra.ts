// Public (unauthenticated) client for the live metrics behind /openinfra, and
// the admin-only export of their history.

import { config } from '@/config/env';
import { fetchWithAuth, isSessionGone, jsonOrThrow } from '@/lib/api/client';

const API_BASE = config.apiBase;

/**
 * A row's health; `offline` once nothing has been heard from it for 90 seconds.
 * `idle` is an engine the proxy that starts it on demand has stopped.
 */
export type OpenInfraStatus = 'online' | 'degraded' | 'idle' | 'offline' | 'unknown';

/** The whole fleet's health, or one deployment's as the page computes it. */
export type FleetHealth = 'healthy' | 'busy' | 'degraded' | 'offline';

/** A server that reports, with its host CPU and memory. */
export interface OpenInfraNode {
  id: string;
  hostname: string;
  region: string | null;
  cluster: string | null;
  status: OpenInfraStatus;
  last_seen_at: number;
  cpu_util_pct: number | null;
  load1: number | null;
  load5: number | null;
  load15: number | null;
  mem_used_mb: number | null;
  mem_total_mb: number | null;
  mem_available_mb: number | null;
  swap_used_mb: number | null;
  procs_running: number | null;
  procs_total: number | null;
  cpu_count: number | null;
  gpu_count: number;
  avg_utilization_pct: number | null;
}

/** One GPU, by its node and index (`id` is `<node_id>:<index>`). */
export interface OpenInfraGpu {
  id: string;
  node_id: string;
  hostname: string;
  region: string | null;
  cluster: string | null;
  gpu_index: number;
  name: string | null;
  driver: string | null;
  memory_total_mb: number | null;
  utilization_pct: number | null;
  memory_util_pct: number | null;
  memory_used_mb: number | null;
  temperature_c: number | null;
  power_w: number | null;
  power_limit_w: number | null;
  fan_speed_pct: number | null;
  clocks_sm_mhz: number | null;
  clocks_mem_mhz: number | null;
  ecc_errors: number | null;
  pstate: string | null;
  status: OpenInfraStatus;
  last_seen_at: number;
  tensor_active: number | null;
  dram_active: number | null;
  pcie_tx_bps: number | null;
  pcie_rx_bps: number | null;
  nvlink_tx_bps: number | null;
  nvlink_rx_bps: number | null;
  sm_occupancy: number | null;
}

/**
 * One inference engine (a deployment): SGLang or vLLM, named by `engine`. The
 * document keeps its historical key, `sglang`, for the list of them.
 */
export interface OpenInfraEngine {
  id: string;
  node_id: string | null;
  hostname: string | null;
  region: string | null;
  name: string | null;
  model_name: string | null;
  engine: string | null;
  status: OpenInfraStatus;
  /** Comma-separated indexes of the node's GPUs this engine runs on. */
  gpu_indexes: string | null;
  last_seen_at: number;
  num_running_reqs: number | null;
  num_queue_reqs: number | null;
  num_used_tokens: number | null;
  token_usage: number | null;
  gen_throughput: number | null;
  cache_hit_rate: number | null;
  prompt_tokens_total: number | null;
  generation_tokens_total: number | null;
  ttft_avg_s: number | null;
  queue_avg_s: number | null;
  prefill_avg_s: number | null;
  e2e_latency_avg_s: number | null;
  tpot_avg_s: number | null;
  sm_util_pct: number | null;
  max_total_num_tokens: number | null;
  num_active_tokens: number | null;
  num_waiting_uncached_tokens: number | null;
  prefill_tps: number | null;
  spec_accept_length: number | null;
  sglang_util_pct: number | null;
  max_running_requests: number | null;
  weight_gb: number | null;
  kv_cache_gb: number | null;
  spec_accept_rate: number | null;
  req_per_min: number | null;
  cached_prefill_tps: number | null;
  chunked_prefill_avg_s: number | null;
  hicache_host_used: number | null;
  hicache_host_total: number | null;
  device_cached_tps: number | null;
  host_cached_tps: number | null;
  loadback_tps: number | null;
  evict_tps: number | null;
  backup_tps: number | null;
  prompt_tokens_avg: number | null;
  uncached_prompt_tokens_avg: number | null;
  generation_tokens_avg: number | null;
  http_error_per_min: number | null;
  retracts: number | null;
}

/** Requests and tokens an engine delivered over one window. */
export interface ServedBucket {
  reqs: number;
  cache_tokens: number;
  prefill_tokens: number;
  decode_tokens: number;
}

export interface ServedServer {
  id: string;
  name: string | null;
  hour: ServedBucket;
  day: ServedBucket;
}

/** One finished request's shape and latency, from the engine's log. No content. */
export interface OpenInfraRequestEvent {
  server_id: string;
  ts: number;
  model: string | null;
  input_len: number | null;
  output_len: number | null;
  cache_len: number | null;
  uncached_len: number | null;
  ttft_s: number | null;
  queue_s: number | null;
  prefill_s: number | null;
  tpot_s: number | null;
  e2e_s: number | null;
  decode_tps: number | null;
  spec_accept_len: number | null;
  spec_accept_rate: number | null;
  batch_size: number | null;
}

/** Where one token count of an engine's requests falls. `count` is how many requests gave it. */
export interface OpenInfraTokenSummary {
  count: number;
  mean: number | null;
  p10: number | null;
  p50: number | null;
  p90: number | null;
}

/** One engine's request shape over the window: the tokens a request reads, reuses and writes. */
export interface OpenInfraRequestShape {
  server_id: string;
  /** The request events summarized: the reporter's sample, not every request served. */
  requests: number;
  input_len: OpenInfraTokenSummary;
  cache_len: OpenInfraTokenSummary;
  output_len: OpenInfraTokenSummary;
}

/** Fleet-wide figures the gateway computes; the page recomputes them per deployment. */
export interface OpenInfraKpis {
  nodes: number;
  nodes_online: number;
  gpus: number;
  gpus_online: number;
  avg_utilization_pct: number | null;
  tensor_active: number | null;
  dram_active: number | null;
  nvlink_gbps: number | null;
  memory_used_mb: number | null;
  memory_total_mb: number | null;
  avg_temperature_c: number | null;
  power_w: number | null;
  sglang_servers: number;
  sglang_online: number;
  running_reqs: number | null;
  queue_reqs: number | null;
  gen_throughput: number | null;
  token_usage: number | null;
  cache_hit_rate: number | null;
  used_tokens: number | null;
  max_tokens: number | null;
  active_tokens: number | null;
  waiting_tokens: number | null;
  prefill_tps: number | null;
  cpu_util_pct: number | null;
  load1: number | null;
  ram_used_mb: number | null;
  ram_total_mb: number | null;
}

/** `GET /public-openinfra`: the current snapshot. Times are milliseconds since the epoch. */
export interface OpenInfraDashboard {
  generated_at: number;
  fleet: FleetHealth;
  kpis: OpenInfraKpis;
  nodes: OpenInfraNode[];
  gpus: OpenInfraGpu[];
  /** The engines, already in the deployment's tab order. */
  sglang: OpenInfraEngine[];
  served: { hour: ServedBucket; day: ServedBucket; servers: ServedServer[] };
  requests: OpenInfraRequestEvent[];
  /** Each engine's request shape over the last `window_ms`. */
  request_shape: { window_ms: number; servers: OpenInfraRequestShape[] };
}

/**
 * `GET /public-openinfra/requests`: every request event the gateway keeps for
 * one engine, newest first. The snapshot lists only the newest of them.
 */
export interface OpenInfraRequests {
  generated_at: number;
  engine: string;
  /** Events kept per engine; older ones are deleted. */
  kept: number;
  requests: OpenInfraRequestEvent[];
}

/** One point of one GPU, engine or node. Its fields depend on which. */
export interface OpenInfraHistoryRow {
  ts: number;
  [field: string]: number | string | null;
}

/** `GET /public-openinfra/history`: one point per series and `grain_ms`. */
export interface OpenInfraHistory {
  generated_at: number;
  grain_ms: number;
  gpu: OpenInfraHistoryRow[];
  sglang: OpenInfraHistoryRow[];
  cpu: OpenInfraHistoryRow[];
}

export type OpenInfraResult<T> =
  | { status: 'ok'; data: T }
  | { status: 'unavailable' }
  | { status: 'error' };

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function isDashboard(value: unknown): value is OpenInfraDashboard {
  return (
    isObject(value) &&
    typeof value.generated_at === 'number' &&
    isObject(value.kpis) &&
    Array.isArray(value.nodes) &&
    Array.isArray(value.gpus) &&
    Array.isArray(value.sglang) &&
    isObject(value.served) &&
    Array.isArray((value.served as Record<string, unknown>).servers) &&
    Array.isArray(value.requests)
  );
}

function isRequests(value: unknown): value is OpenInfraRequests {
  return (
    isObject(value) &&
    typeof value.engine === 'string' &&
    typeof value.kept === 'number' &&
    Array.isArray(value.requests)
  );
}

function isHistory(value: unknown): value is OpenInfraHistory {
  return (
    isObject(value) &&
    typeof value.grain_ms === 'number' &&
    Array.isArray(value.gpu) &&
    Array.isArray(value.sglang) &&
    Array.isArray(value.cpu)
  );
}

/**
 * How long one read may take. The page asks again only once a read has
 * answered, so a connection that hangs must not hold its refreshes forever.
 */
const READ_TIMEOUT_MS = 60_000;

async function getDocument<T>(
  path: string,
  valid: (value: unknown) => value is T,
): Promise<OpenInfraResult<T>> {
  try {
    const resp = await fetch(`${API_BASE}${path}`, {
      headers: { Accept: 'application/json' },
      signal: AbortSignal.timeout(READ_TIMEOUT_MS),
    });
    // The deployment does not publish the page.
    if (resp.status === 404) return { status: 'unavailable' };
    if (!resp.ok) return { status: 'error' };
    const body: unknown = await resp.json();
    return valid(body) ? { status: 'ok', data: body } : { status: 'error' };
  } catch {
    return { status: 'error' };
  }
}

/**
 * Fetch the current snapshot.
 *
 * Resolves to `unavailable` when the deployment does not publish OpenInfra and
 * to `error` on any other failure, so the page can say which it is.
 */
export function getOpenInfraDashboard(): Promise<OpenInfraResult<OpenInfraDashboard>> {
  return getDocument('/public-openinfra', isDashboard);
}

/**
 * Fetch every request event kept for the engine `engine`: the id the dashboard
 * lists it under, which for an engine named by its address is its alias.
 * `unavailable` when the deployment does not publish OpenInfra, or no such
 * engine reported.
 */
export function getOpenInfraRequests(engine: string): Promise<OpenInfraResult<OpenInfraRequests>> {
  const query = new URLSearchParams({ engine });
  return getDocument(`/public-openinfra/requests?${query.toString()}`, isRequests);
}

/**
 * A history's outcomes: the snapshot's three, two refusals of a fine one
 * (more points a line than anyone may read), and one of an administrator's.
 * `password`: the password is missing or wrong. `locked`: the deployment has
 * set none, so serves none. `admin`: only an administrator's session reads
 * this spacing, and the reader's is not one, or no longer is.
 */
export type OpenInfraHistoryResult =
  | OpenInfraResult<OpenInfraHistory>
  | { status: 'password' }
  | { status: 'locked' }
  | { status: 'admin' };

/** The gateway's `error.type` for a spacing the public history serves to no one. */
const ADMIN_ONLY_ERROR = 'openinfra_admin_only';

/** The `detail.error.type` of a refusal, or '' when it has none. */
async function refusalType(resp: Response): Promise<string> {
  try {
    const body: unknown = await resp.json();
    if (!isObject(body) || !isObject(body.detail) || !isObject(body.detail.error)) return '';
    const type = body.detail.error.type;
    return typeof type === 'string' ? type : '';
  } catch {
    return '';
  }
}

/** The spacing of a history's points, when the reader chose one. */
export interface HistoryGrain {
  /** Seconds between points. */
  grain: number;
  /** The password for a fine history, when the reader gave one. */
  password?: string;
  /**
   * Read as this tab's administrator session, through the admin API: every
   * spacing, one-second points included, without the password.
   */
  admin?: boolean;
}

/**
 * Fetch the history of the last `hours` hours, one point per `grain` seconds
 * or, without one, at the range's own spacing.
 */
export async function getOpenInfraHistory(
  hours: number,
  chosen?: HistoryGrain,
): Promise<OpenInfraHistoryResult> {
  const query = new URLSearchParams({ hours: String(hours) });
  if (!chosen) return getDocument(`/public-openinfra/history?${query.toString()}`, isHistory);
  query.set('grain', String(chosen.grain));
  if (chosen.admin) {
    try {
      const resp = await fetchWithAuth(API_BASE, `/admin/openinfra/history?${query.toString()}`, {
        headers: { Accept: 'application/json' },
        signal: AbortSignal.timeout(READ_TIMEOUT_MS),
      });
      // The session ended, or the account is no longer an administrator.
      if (resp.status === 401 || resp.status === 403) return { status: 'admin' };
      if (resp.status === 404) return { status: 'unavailable' };
      if (!resp.ok) return { status: 'error' };
      const body: unknown = await resp.json();
      return isHistory(body) ? { status: 'ok', data: body } : { status: 'error' };
    } catch (err) {
      // A session that ended or was replaced is thrown rather than answered.
      return isSessionGone(err) ? { status: 'admin' } : { status: 'error' };
    }
  }
  const headers: Record<string, string> = { Accept: 'application/json' };
  if (chosen.password) headers['X-OpenInfra-Password'] = chosen.password;
  try {
    const resp = await fetch(`${API_BASE}/public-openinfra/history?${query.toString()}`, {
      headers,
      signal: AbortSignal.timeout(READ_TIMEOUT_MS),
    });
    if (resp.status === 401) return { status: 'password' };
    if (resp.status === 403) {
      return (await refusalType(resp)) === ADMIN_ONLY_ERROR
        ? { status: 'admin' }
        : { status: 'locked' };
    }
    if (resp.status === 404) return { status: 'unavailable' };
    if (!resp.ok) return { status: 'error' };
    const body: unknown = await resp.json();
    return isHistory(body) ? { status: 'ok', data: body } : { status: 'error' };
  } catch {
    return { status: 'error' };
  }
}

/** How many days of history an administrator may export. */
export const EXPORT_DAYS = [1, 7, 14, 30] as const;
export type ExportDays = (typeof EXPORT_DAYS)[number];

/**
 * Download the last `days` days of history, the identities and the served
 * totals as one JSON file: one point per `grain` seconds or, without one, at
 * the window's own spacing (an hour). Administrators only: the request goes
 * as this tab's session, and a refusal is thrown as the gateway's error.
 *
 * Returns the file name and contents; the caller hands them to the browser.
 */
export async function exportOpenInfra(
  days: ExportDays,
  grain: number | null = null,
): Promise<{ filename: string; blob: Blob }> {
  const query = new URLSearchParams({ days: String(days) });
  if (grain !== null) query.set('grain', String(grain));
  const resp = await fetchWithAuth(API_BASE, `/admin/openinfra/export?${query.toString()}`, {
    cache: 'no-store',
  });
  if (!resp.ok) await jsonOrThrow(resp);
  const blob = await resp.blob();
  // Hidden from a script when the gateway is on another origin; then the
  // default name stands.
  const match = /filename="([^"]+)"/.exec(resp.headers.get('Content-Disposition') ?? '');
  const spacing = grain === null ? '' : `-${grain}s`;
  return { filename: match ? match[1] : `openinfra-export-${days}d${spacing}.json`, blob };
}
