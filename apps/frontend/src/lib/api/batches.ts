import { fetchWithAuth, jsonOrThrow, uploadWithAuth, type UploadProgress } from './client';
import { config } from '@/config/env';

const API_BASE = config.apiBase;

/** The statuses a batch shows, the same for every target (those of `/v1/batches`). */
export type BatchStatus =
  | 'validating'
  | 'in_progress'
  | 'finalizing'
  | 'completed'
  | 'failed'
  | 'expired'
  | 'cancelling'
  | 'cancelled';

/**
 * How the console groups a batch, from the status it shows and (completed)
 * its counts -- computed by the gateway, so the list, the filter and the
 * details agree: `processing` (validating, running, finalizing results or
 * cancelling), `completed` (every request succeeded), `issues` (failed,
 * execution window ran out, or completed with an unsuccessful request) and
 * `cancelled` (the cancel has finished).
 */
export type BatchCategory = 'processing' | 'completed' | 'issues' | 'cancelled';
export const BATCH_CATEGORIES: BatchCategory[] = ['processing', 'completed', 'issues', 'cancelled'];

/** What a batch runs: the endpoint each of its requests targets. */
export type BatchTarget = 'chat' | 'completions' | 'embeddings' | 'messages' | 'responses';

/** How a batch's requests arrived: directly in the create call, or as a JSONL file. */
export type BatchInput = 'inline' | 'file';

/**
 * One batch as the console shows it. Every batch has the same shape and status
 * words, whatever its target or how its requests arrived -- including those
 * the retired Message Batches API stored.
 */
export interface ConsoleBatch {
  id: string;
  user_id?: string | null;
  /** The stored input kind, for diagnosis only; use `input` to show it. */
  api_surface: string;
  input: BatchInput;
  target: BatchTarget | null;
  endpoint: string | null;
  status: BatchStatus;
  /** The console's group of `status` (see `BatchCategory`); what the page shows first. */
  category: BatchCategory;
  phase: string | null;
  models: string[];
  /** Requests in the batch, and how many have completed or failed (cancelled ones apart). */
  request_counts: { total: number; completed: number; failed: number };
  cancelled: number;
  expired: number;
  usage: {
    input_tokens: number;
    output_tokens: number;
    total_tokens: number;
    /**
     * The part of `input_tokens` the upstream served from its prompt cache.
     * Null for a batch stored before cache hits were recorded.
     */
    cached_input_tokens: number | null;
  };
  /** What the batch's finished attempts were billed; attempts of unknown cost are not in it. */
  cost_usd: number;
  /** Attempts whose cost is unknown (an upstream may have run without reporting back). */
  cost_unknown_attempts: number;
  created_at: number | null;
  /** When its requests began to run; null while it is validating. */
  started_at: number | null;
  expires_at: number | null;
  ended_at: number | null;
  results_expires_at: number | null;
  input_file_id: string | null;
  output_file_id: string | null;
  error_file_id: string | null;
  results_available: boolean;
  metadata: Record<string, string> | null;
  error: { code?: string; message?: string } | null;
  validation_error: { data?: { code?: string; message?: string; line?: number | null }[] } | null;
  protocol_profile: string | null;
  /** The name and description given in the console (null for a batch the API created). */
  name?: string | null;
  /** The owner's display (or login) name and email: in the administrators' list only. */
  user_name?: string | null;
  user_email?: string | null;
  description?: string | null;
  /** `console` or `api`: where the batch was created. */
  created_via?: 'console' | 'api';
  /**
   * Set while the batch is paused: until when, and why (`quota`, `role`,
   * `organization_suspended`, or null if unknown).
   */
  paused_until?: number | null;
  paused_reason?:
    | 'quota'
    | 'monthly_quota'
    | 'role'
    | 'key_budget'
    | 'project_budget'
    | 'account_budget'
    | 'organization_suspended'
    | string
    | null;
  /**
   * In the administrators' list only: what the open requests of an open batch
   * are doing now; null once the batch has finished, and missing from a
   * gateway older than this field.
   */
  activity?: BatchActivity | null;
}

/**
 * An open batch's open requests now. `running` run under a live lease;
 * `stalled` were left running by a worker that stopped (the next claim takes
 * them back); `queued` wait to run, `deferred` of them until a retry or
 * capacity delay is over, the earliest at `next_attempt_at` (epoch seconds;
 * null when none is deferred).
 */
export interface BatchActivity {
  running: number;
  stalled: number;
  queued: number;
  deferred: number;
  next_attempt_at: number | null;
  /**
   * `queued` and `deferred` by model, for each model the batch has open
   * (queued or running) requests of; missing from a gateway older than this
   * field.
   */
  models?: Record<string, { queued: number; deferred: number }>;
}

/** A source file's state for its owner. */
export interface BatchSourceState {
  id: string | null;
  state: 'available' | 'deleted' | 'expired' | 'missing';
  filename?: string | null;
  sha256?: string | null;
  bytes?: number;
  expires_at?: number | null;
  derived?: boolean;
}

/** How a console batch was configured. */
export interface BatchCreation {
  source_file_id: string | null;
  source_filename: string | null;
  source_sha256: string | null;
  endpoint: string | null;
  type_source: 'url' | 'structure' | 'choice' | null;
  overrides: BatchOverrides;
  confirmed_model: { requested: string; canonical: string } | null;
  credential_key_prefix: string | null;
  copied_from: string | null;
  stores_copy: boolean;
}

/**
 * Whether a batch can be copied into a new one: `ready` (its source is kept),
 * `reupload` (its type can be created but its source is gone: upload it
 * again, the settings carry over) or `unavailable` (`inline_input`: no input
 * file; `unsupported_target`: a type the console does not create yet).
 */
export interface BatchCopy {
  state: 'ready' | 'reupload' | 'unavailable';
  reason: 'inline_input' | 'unsupported_target' | 'source_unavailable' | null;
}

export interface BatchDetail extends ConsoleBatch {
  creation: BatchCreation | null;
  source: BatchSourceState | null;
  copy: BatchCopy;
}

export interface ConsoleBatchPage {
  object: 'list';
  data: ConsoleBatch[];
  has_more: boolean;
  last_id: string | null;
  /** The category this page was filtered by, as the gateway applied it (null: none). */
  category?: BatchCategory | null;
}

/**
 * What the console offers the signed-in user for Batch.
 *
 * `status` is `disabled` when `BATCH_ENABLED` is off and `unavailable` when it
 * is on but the gateway's batch store is not ready. `role_may_submit` says only
 * whether the user's role reaches `min_role`, not whether a submission would
 * pass quotas. `has_history` is null when it could not be looked up (and when
 * Batch is not enabled); `show_entry` then still holds for a possible history.
 */
export interface BatchCapabilities {
  user_id: string;
  status: 'enabled' | 'disabled' | 'unavailable';
  enabled: boolean;
  min_role: string;
  role_may_submit: boolean;
  has_history: boolean | null;
  history_error: boolean;
  show_entry: boolean;
}

export async function getMyBatchCapabilities(): Promise<BatchCapabilities> {
  const resp = await fetchWithAuth(API_BASE, '/user/batch-capabilities');
  return jsonOrThrow<BatchCapabilities>(resp);
}

/** Filters of the batch list: a category, and a name or exact id. */
interface MyBatchFilters {
  category?: BatchCategory | '';
  q?: string;
}

/** The signed-in user's batches, newest first. */
export async function listMyBatches(
  after?: string | null,
  limit = 20,
  filters: MyBatchFilters = {},
): Promise<ConsoleBatchPage> {
  const params = new URLSearchParams({ limit: String(limit) });
  if (after) params.set('after', after);
  if (filters.category) params.set('category', filters.category);
  if (filters.q?.trim()) params.set('q', filters.q.trim());
  const resp = await fetchWithAuth(API_BASE, `/user/batches?${params.toString()}`);
  return jsonOrThrow<ConsoleBatchPage>(resp);
}

/** One of the signed-in user's batches, with how it was created and whether it can be copied. */
export async function getMyBatch(batchId: string): Promise<BatchDetail> {
  const resp = await fetchWithAuth(API_BASE, `/user/batches/${encodeURIComponent(batchId)}`);
  return jsonOrThrow<BatchDetail>(resp);
}

export async function cancelMyBatch(batchId: string): Promise<ConsoleBatch> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/user/batches/${encodeURIComponent(batchId)}/cancel`,
    {
      method: 'POST',
    },
  );
  return jsonOrThrow<ConsoleBatch>(resp);
}

export async function deleteMyBatch(batchId: string): Promise<{ id: string; deleted: boolean }> {
  const resp = await fetchWithAuth(API_BASE, `/user/batches/${encodeURIComponent(batchId)}`, {
    method: 'DELETE',
  });
  return jsonOrThrow<{ id: string; deleted: boolean }>(resp);
}

/** Which result file to download: all results, or a file batch's outputs or errors. */
export type ResultKind = 'all' | 'output' | 'error';

/** Fetch a JSONL download and hand it to the browser to save as `filename`. */
async function saveDownload(path: string, filename: string): Promise<void> {
  const resp = await fetchWithAuth(API_BASE, path);
  if (!resp.ok) {
    await jsonOrThrow<never>(resp);
    return;
  }
  const blob = await resp.blob();
  if (typeof URL.createObjectURL !== 'function') return;
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(url);
}

/** Download a finished batch's results as a JSONL file the browser saves. */
export async function downloadMyResults(batchId: string, kind: ResultKind = 'all'): Promise<void> {
  const params = new URLSearchParams({ kind });
  await saveDownload(
    `/user/batches/${encodeURIComponent(batchId)}/results?${params.toString()}`,
    `${batchId}_${kind}.jsonl`,
  );
}

/** Download a batch's stored requests (`custom_id, method, url, body` lines). */
export async function downloadStoredRequests(batchId: string): Promise<void> {
  await saveDownload(
    `/user/batches/${encodeURIComponent(batchId)}/requests`,
    `${batchId}_requests.jsonl`,
  );
}

/** Download a finished Chat or Embeddings batch's failed, expired and cancelled requests. */
export async function downloadUnfinishedRequests(batchId: string): Promise<void> {
  await saveDownload(
    `/user/batches/${encodeURIComponent(batchId)}/unfinished-requests`,
    `${batchId}_unfinished.jsonl`,
  );
}

/** Download one of the user's uploaded files as stored. */
export async function downloadSourceFile(fileId: string, filename: string): Promise<void> {
  await saveDownload(`/user/batch-files/${encodeURIComponent(fileId)}/content`, filename);
}

// -- creating a batch in the console -------------------------------------------------

/** The two types the console creates. */
export type ConsoleTarget = 'chat' | 'embeddings';

export interface CatalogModel {
  id: string;
  name: string;
  max_output_length: number;
  supported_sampling_parameters: string[];
}

/** What the create page shows: limits, usage, the run credential and the models. */
export interface BatchCreateContext {
  user_id: string;
  role_may_submit: boolean;
  min_role: string;
  submission_enabled: boolean;
  limits: {
    max_file_bytes: number;
    max_line_bytes: number;
    max_requests: number;
    uploads_per_hour: number;
    files_max_total_bytes: number;
    max_active_batches: number;
    file_retention_days: number;
    result_retention_days: number;
    /** Null when new batches have no window: none of their requests expire. */
    completion_window_hours: number | null;
    /** How long the gateway is certain to recognise a submission key again. */
    submission_replay_seconds: number;
  };
  usage: { stored_bytes: number; uploads_last_hour: number; active_batches: number };
  /** The active API key a batch runs under -- its prefix and an opaque revision only. */
  credential: { key_id: string; key_prefix: string; revision: string } | null;
  quota: { daily_usd: number | null; spent_today_usd: number | null } | null;
  models: Record<ConsoleTarget, CatalogModel[]>;
}

export async function getCreateContext(): Promise<BatchCreateContext> {
  const resp = await fetchWithAuth(API_BASE, '/user/batch-create/context');
  return jsonOrThrow<BatchCreateContext>(resp);
}

/** An uploaded source file. */
export interface BatchSourceFile {
  id: string;
  bytes: number;
  created_at: number;
  expires_at: number | null;
  filename: string | null;
  sha256: string | null;
  line_count: number | null;
}

export interface BatchSourceFileList {
  data: BatchSourceFile[];
  has_more: boolean;
  usage: { stored_bytes: number; uploads_last_hour: number };
  files_max_total_bytes: number;
}

export async function listSourceFiles(): Promise<BatchSourceFileList> {
  const resp = await fetchWithAuth(API_BASE, '/user/batch-files');
  return jsonOrThrow<BatchSourceFileList>(resp);
}

export async function deleteSourceFile(fileId: string): Promise<{ id: string; deleted: boolean }> {
  const resp = await fetchWithAuth(API_BASE, `/user/batch-files/${encodeURIComponent(fileId)}`, {
    method: 'DELETE',
  });
  return jsonOrThrow<{ id: string; deleted: boolean }>(resp);
}

/** Upload a JSONL source file, with progress; cancelled through `signal`. */
export async function uploadSourceFile(
  file: File,
  options: {
    /** The account the page shows; an upload never lands in, or answers, another. */
    expectedUserId: string;
    onProgress?: (progress: UploadProgress) => void;
    signal?: AbortSignal;
  },
): Promise<BatchSourceFile> {
  const form = new FormData();
  form.append('purpose', 'batch');
  form.append('file', file, file.name);
  const resp = await uploadWithAuth(API_BASE, '/user/batch-files', form, options);
  return jsonOrThrow<BatchSourceFile>(resp);
}

export interface BatchOverrides {
  model?: string;
  temperature?: number;
  max_tokens?: number;
}

/** One problem the preflight found: where, and what to change -- never the request itself. */
export interface PreflightError {
  line: number | null;
  custom_id: string | null;
  field: string | null;
  code: string;
  message: string;
}

export interface ParamDistribution {
  values: Record<string, number>;
  other: number;
  unset: number;
}

export interface PreflightReport {
  source: {
    id: string;
    filename: string | null;
    sha256: string | null;
    bytes: number;
    lines: number;
    expires_at?: number | null;
  };
  detected: {
    type: ConsoleTarget | null;
    endpoint: string | null;
    source: 'url' | 'structure' | 'choice' | null;
    needs_type_choice: boolean;
    rows: { chat: number; embeddings: number; undetermined: number };
    url_missing_rows: number;
    models: { name: string; rows: number; available: boolean; canonical: string | null }[];
    /** Lines whose model is not among the first 50 that `models` lists. */
    models_other_rows: number;
    model_unset_rows: number;
  };
  params: Partial<Record<'temperature' | 'max_tokens', ParamDistribution>>;
  other_params: Record<string, number>;
  /** Lines carrying a parameter past the first 50 that `other_params` lists. */
  other_params_other_rows: number;
  model_resolution: { requested: string; canonical: string } | null;
  valid: boolean;
  request_count: number;
  stores_copy: boolean;
  error_count: number;
  errors_truncated: boolean;
  errors: PreflightError[];
  preview: {
    line: number;
    custom_id: string;
    filled: string[];
    truncated: boolean;
    request: Record<string, unknown>;
  }[];
}

/** An error the create page acts on, with the gateway's reason code when it gave one. */
export class BatchConsoleError extends Error {
  constructor(
    public status: number,
    public code: string | null,
    message: string,
    public report: PreflightReport | null = null,
  ) {
    super(message);
    this.name = 'BatchConsoleError';
  }
}

async function consoleJson<T>(resp: Response): Promise<T> {
  if (resp.ok) return (await resp.json()) as T;
  let data: Record<string, unknown> | null = null;
  try {
    data = (await resp.json()) as Record<string, unknown>;
  } catch {
    // Not JSON: an edge proxy's page. The status still says what happened.
  }
  const error = (data?.error ?? null) as Record<string, unknown> | null;
  const detail = data?.detail;
  const message =
    (typeof error?.message === 'string' && error.message) ||
    (typeof detail === 'string' && detail) ||
    `HTTP ${resp.status}`;
  const code = typeof error?.code === 'string' ? error.code : null;
  const report = (error?.report as PreflightReport | undefined) ?? null;
  throw new BatchConsoleError(resp.status, code, message, report);
}

export async function preflightSource(request: {
  source_file_id: string;
  phase: 'identify' | 'validate';
  endpoint?: string | null;
  overrides?: BatchOverrides;
}): Promise<PreflightReport> {
  const resp = await fetchWithAuth(API_BASE, '/user/batch-preflight', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(request),
  });
  return consoleJson<PreflightReport>(resp);
}

/** What a confirmed submission sends: the source, type, settings, model and credential. */
export interface ConsoleSubmission {
  source_file_id: string;
  source_sha256: string;
  endpoint: string;
  overrides: BatchOverrides;
  confirmed_model: { requested: string; canonical: string };
  credential: { key_id: string; revision: string };
  name: string;
  description: string;
  copied_from: string | null;
}

/** Submit under `key`; the same key and body always name the same batch. */
export async function createConsoleBatch(
  submission: ConsoleSubmission,
  key: string,
): Promise<BatchDetail> {
  const resp = await fetchWithAuth(API_BASE, '/user/batches', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'Idempotency-Key': key },
    body: JSON.stringify(submission),
  });
  return consoleJson<BatchDetail>(resp);
}

/** What a submission key is known to have created, read only. */
export interface SubmissionLookup {
  state: 'created' | 'deleted' | 'unknown';
  batch: BatchDetail | null;
}

export async function findSubmission(key: string): Promise<SubmissionLookup> {
  const resp = await fetchWithAuth(API_BASE, `/user/batch-submissions/${encodeURIComponent(key)}`);
  return consoleJson<SubmissionLookup>(resp);
}

/** A user's batch webhook. `secret` is present only right after it was created or rotated. */
export interface BatchWebhook {
  configured: boolean;
  url?: string;
  enabled?: boolean;
  created_at?: number | null;
  updated_at?: number | null;
  secret?: string;
}

export interface BatchWebhookEvent {
  id: string;
  batch_id: string;
  type: string;
  status: 'pending' | 'delivered' | 'failed';
  attempts: number;
  last_status_code: number | null;
  last_error: string | null;
  created_at: number | null;
  delivered_at: number | null;
  next_attempt_at: number | null;
}

export async function getMyWebhook(): Promise<BatchWebhook> {
  const resp = await fetchWithAuth(API_BASE, '/user/batch-webhook');
  return jsonOrThrow<BatchWebhook>(resp);
}

export async function saveMyWebhook(settings: {
  url: string;
  enabled: boolean;
  rotate_secret?: boolean;
}): Promise<BatchWebhook> {
  const resp = await fetchWithAuth(API_BASE, '/user/batch-webhook', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(settings),
  });
  return jsonOrThrow<BatchWebhook>(resp);
}

export async function deleteMyWebhook(): Promise<{ deleted: boolean }> {
  const resp = await fetchWithAuth(API_BASE, '/user/batch-webhook', { method: 'DELETE' });
  return jsonOrThrow<{ deleted: boolean }>(resp);
}

export async function listMyWebhookEvents(): Promise<{ data: BatchWebhookEvent[] }> {
  const resp = await fetchWithAuth(API_BASE, '/user/batch-webhook/events');
  return jsonOrThrow<{ data: BatchWebhookEvent[] }>(resp);
}

// -- administrators ------------------------------------------------------------------

interface AdminBatchFilters {
  userId?: string;
  /** A status as the list shows it (a file batch being sealed is `finalizing`). */
  status?: BatchStatus | '';
  /**
   * A group of statuses (see `BatchCategory`), or `finished` for every group
   * but `processing`; empty: every batch.
   */
  category?: BatchCategory | 'finished' | '';
  after?: string | null;
  /** Batches per page: 50 by default, at most 500 (every open batch at once). */
  limit?: number;
}

/** Every user's batches, newest first. */
export async function listAllBatches(filters: AdminBatchFilters = {}): Promise<ConsoleBatchPage> {
  const params = new URLSearchParams({ limit: String(filters.limit ?? 50) });
  if (filters.userId) params.set('user_id', filters.userId);
  if (filters.status) params.set('status', filters.status);
  if (filters.category) params.set('category', filters.category);
  if (filters.after) params.set('after', filters.after);
  const resp = await fetchWithAuth(API_BASE, `/admin/batch/jobs?${params.toString()}`);
  return jsonOrThrow<ConsoleBatchPage>(resp);
}

export interface AdminBatchUserSummary {
  user_id: string;
  batches: number;
  active: number;
  requests: number;
  completed: number;
  failed: number;
  /** Requests a cancel settled before they ran: done, never answered. */
  cancelled: number;
  /**
   * Requests that never started before their batch's window closed: a part of
   * `failed`, as in each batch's counts.
   */
  expired: number;
  cost_usd: number;
  prompt_tokens: number;
  completion_tokens: number;
  unknown_cost_attempts: number;
  /** Of `prompt_tokens`, those served from a prompt cache, over the batches that recorded it. */
  cached_tokens: number;
  /** Batches stored before cached input was recorded: left out of `cached_tokens`. */
  cache_unrecorded_batches: number;
  last_created_at: number | null;
  /** The owner's display (or login) name and email, when the account has them. */
  user_name?: string | null;
  email?: string | null;
}

export interface AdminBatchSummary {
  users: AdminBatchUserSummary[];
  totals: Omit<AdminBatchUserSummary, 'user_id' | 'last_created_at' | 'user_name' | 'email'>;
}

export async function getBatchSummary(): Promise<AdminBatchSummary> {
  const resp = await fetchWithAuth(API_BASE, '/admin/batch/summary');
  return jsonOrThrow<AdminBatchSummary>(resp);
}

/** One request of a batch, with what was sent and answered: administrators only. */
export interface AdminBatchItem {
  id: number;
  custom_id: string;
  model_id: string;
  status: string;
  status_code: number | null;
  attempts: number;
  /** The request body as it was stored. */
  request: unknown;
  /** The answer, once the request succeeded. */
  response: unknown;
  error: { code?: string; message?: string } | null;
  prompt_tokens: number | null;
  completion_tokens: number | null;
  completed_at: number | null;
}

interface AdminBatchItemPage {
  object: 'list';
  data: AdminBatchItem[];
  has_more: boolean;
  last_id: number | null;
}

/**
 * A page of one batch's requests with their prompts and answers. Refused (403)
 * where the gateway does not keep prompts; opening the first page is audited.
 */
export async function getAdminBatchRequests(
  batchId: string,
  after = 0,
  limit = 25,
): Promise<AdminBatchItemPage> {
  const params = new URLSearchParams({ after: String(after), limit: String(limit) });
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/batch/jobs/${encodeURIComponent(batchId)}/requests?${params.toString()}`,
  );
  return jsonOrThrow<AdminBatchItemPage>(resp);
}

/** One model's open batch requests, across the deployment. Times are epoch seconds. */
export interface BatchHealthModel {
  model_id: string;
  /** Running under a live lease. */
  running: number;
  /** Running, but the lease ran out: the worker stopped without handing them back. */
  stalled: number;
  /** Queued and due: waiting only for capacity. */
  ready: number;
  /** Queued, waiting out a retry backoff or a capacity wait. */
  backing_off: number;
  /** Queued in a batch paused for its owner's quota, budget or role. */
  paused: number;
  /** Queued in a batch nothing may be claimed from for another reason. */
  held: number;
  /** Queued after a failed attempt. */
  retrying: number;
  /** The owners of the ready requests: each runs only their role's batch quota at a time per worker. */
  ready_owners: number;
  oldest_ready_at: number | null;
  next_retry_at: number | null;
  /** Interactive requests in flight on the model, which batch work yields to. */
  interactive: number;
  max_concurrency: number | null;
  effective_concurrency: number;
  /** How many more batch requests the model may start now: its cap, less interactive load and what runs. */
  room: number;
  /**
   * It runs batch work only on lab machines, and those are switched off for
   * batch work now; missing from a gateway older than this field.
   */
  lab_paused?: boolean;
  /**
   * Its batch work may run on a lab machine (a lab route its router serves and
   * its batch choice allows, switched on or not), so a wait for a GPU may be a
   * lab machine's batch engine that is not running; missing from a gateway
   * older than this field.
   */
  lab_routes?: boolean;
}

export interface BatchHealthWorker {
  worker_id: string;
  running: number;
  stalled: number;
  lease_expires_at: number | null;
  /** Its last heartbeat; null when it published none lately. */
  seen_at: number | null;
}

export interface BatchHealthPause {
  reason: string;
  batches: number;
  users: number;
  until: number | null;
}

export interface BatchHealthOutcome {
  /** `succeeded`, `failed`, `retry`, `released`, `abandoned`; null while running. */
  outcome: string | null;
  code: string | null;
  attempts: number;
}

/** Why the worker of the process that answered claims none of an owner's requests now. */
export interface BatchOwnerHold {
  user_id: string;
  reason: 'plan' | 'project' | 'project_busy' | 'spend';
  running: number;
  limit: number | null;
}

/** What only the worker of the process that answered knows. */
export interface BatchWorkerSnapshot {
  worker_id: string;
  running: boolean;
  enabled: boolean | null;
  /** Handing its work over for a release: it claims nothing new. */
  draining: boolean;
  items_running: number;
  models_running: Record<string, number>;
  /** Models it gives no new claims until `until`: after failures in a row, or queued upstream. */
  model_holds: { model_id: string; reason: 'failures' | 'queued'; until: number }[];
  models_waiting_for_capacity: { model_id: string; since: number }[];
  /**
   * Models it tries with one request at a time after such a wait, until one
   * succeeds; missing from a gateway older than this field.
   */
  probing?: string[];
  failure_streaks: Record<string, number>;
  cooldown_failures: number;
  owners_held: number;
  /**
   * Owners whose requests it claims none of now, and why: as many run here as
   * their plan's quota or their project's cap allows (`plan`, `project`, with
   * that `limit`), what their running requests may still cost fills their
   * quota or budget (`spend`), or their project had no slot free at their
   * last try, its interactive requests and other members sharing it
   * (`project_busy`, `limit` its cap if known). `running`: their requests
   * running in this process. Missing from a gateway older than this field.
   */
  owner_holds?: BatchOwnerHold[];
  shared_load_unavailable: boolean;
}

export interface BatchHealth {
  generated_at: number;
  enabled: boolean;
  default_concurrency: number;
  yield_to_interactive: boolean;
  interactive_reserve: number;
  /** Each owner's batch quota by role: their requests one worker runs at a time (0: no cap). */
  role_concurrency: Record<string, number>;
  /** How far back `recent` counts. */
  recent_seconds: number;
  models: BatchHealthModel[];
  workers: BatchHealthWorker[];
  paused: BatchHealthPause[];
  /** The attempts of unfinished batches that ended within `recent_seconds`. */
  recent: BatchHealthOutcome[];
  this_worker: BatchWorkerSnapshot | null;
}

/** What batch work is doing now, across the deployment, and why it waits. */
export async function getBatchHealth(): Promise<BatchHealth> {
  const resp = await fetchWithAuth(API_BASE, '/admin/batch/health');
  return jsonOrThrow<BatchHealth>(resp);
}

/** The status a batch request has. */
export type BatchItemStatus =
  | 'queued'
  | 'running'
  | 'completed'
  | 'failed'
  | 'cancelled'
  | 'expired';

/** One request of a batch as the worker sees it, without what it sent or was answered. */
export interface AdminBatchItemStatus {
  id: number;
  custom_id: string;
  model_id: string;
  status: BatchItemStatus;
  attempts: number;
  next_attempt_at: number | null;
  claimed_by: string | null;
  lease_expires_at: number | null;
  started_at: number | null;
  completed_at: number | null;
  status_code: number | null;
  /** The last attempt's error. */
  error: { code: string | null; message: string | null; status: number | null } | null;
  prompt_tokens: number | null;
  completion_tokens: number | null;
  cost_usd: number | null;
  cost_status: string | null;
  request_id: string | null;
}

export interface AdminBatchBreakdown {
  /** Requests by status and the code of their last error. */
  items: { status: string; code: string | null; items: number; attempts: number }[];
  /** Every attempt by outcome and error code, retries of requests that succeeded included. */
  attempts: BatchHealthOutcome[];
}

export interface AdminBatchItemStatusPage {
  /** The server's clock when it answered, epoch seconds. */
  generated_at: number;
  object: 'list';
  data: AdminBatchItemStatus[];
  has_more: boolean;
  last_id: number | null;
  /** On the first page only. */
  breakdown: AdminBatchBreakdown | null;
}

/** A page of one batch's requests with their attempts and errors; no content, no audit. */
export async function getAdminBatchItems(
  batchId: string,
  options: { status?: BatchItemStatus | ''; after?: number; limit?: number } = {},
): Promise<AdminBatchItemStatusPage> {
  const params = new URLSearchParams({
    after: String(options.after ?? 0),
    limit: String(options.limit ?? 50),
  });
  if (options.status) params.set('status', options.status);
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/batch/jobs/${encodeURIComponent(batchId)}/items?${params.toString()}`,
  );
  return jsonOrThrow<AdminBatchItemStatusPage>(resp);
}

export async function adminCancelBatch(batchId: string): Promise<ConsoleBatch> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/batch/jobs/${encodeURIComponent(batchId)}/cancel`,
    { method: 'POST' },
  );
  return jsonOrThrow<ConsoleBatch>(resp);
}

/** Statuses after which a batch never changes again. */
export const FINAL_STATUSES = new Set<BatchStatus>(['completed', 'failed', 'expired', 'cancelled']);

/** Whether a batch can still be cancelled. */
export function isCancellable(batch: ConsoleBatch): boolean {
  return ['validating', 'in_progress'].includes(batch.status) && batch.phase !== 'sealing';
}

// ----------------------------------------------------------------------------
// Model queue — an on-demand model host's scheduler queue (Admin → Batches → Models)
// ----------------------------------------------------------------------------

/** One scheduler job serving, or waiting to serve, a model. Times are epoch seconds. */
export interface ModelQueueJob {
  job_id: string | null;
  /** The scheduler's own state, e.g. `PENDING` or `RUNNING`. */
  state: string;
  /** Why a pending job waits, as the scheduler says (`Priority`, `Resources`, …). */
  reason: string | null;
  partition: string | null;
  /** The node(s) a running job holds. */
  nodes: string | null;
  submitted_at: number | null;
  started_at: number | null;
  /** The scheduler's estimate of when a pending job starts. */
  expected_start_at: number | null;
  /** When a running job's walltime ends. */
  ends_at: number | null;
}

export interface ModelQueueModel {
  /** The name the host serves the model under. */
  model: string;
  /**
   * How the host stands with the model: usually `serving`, `loading`, `queued`
   * (waiting for a GPU) or `idle`; kept open for a host that reports another.
   */
  state: string;
  job_name: string | null;
  last_request_at: number | null;
  walltime_seconds: number | null;
  startup_estimate_seconds: number | null;
  partitions: string | null;
  constraint: string | null;
  /** Nodes its next job keeps off, after failures there. */
  avoided_nodes: string[];
  jobs: ModelQueueJob[];
  /** This gateway's models routed to it on the host. */
  gateway_models: string[];
  /** Batch requests of those models waiting / running; null when unknown. */
  batch_queued: number | null;
  batch_running: number | null;
}

export interface ModelQueueFailedNode {
  node: string;
  jobs: string[];
  last_failed_at: number | null;
  avoided_until: number | null;
  /** Every model's jobs avoid it, not only those that failed there. */
  avoided_by_all: boolean;
}

export interface ModelQueuePolicy {
  pending_idle_cancel_seconds: number | null;
  running_idle_stop_seconds: number | null;
  renew_before_seconds: number | null;
  node_avoid_seconds: number | null;
}

export interface ModelQueue {
  /** Whether `MODEL_QUEUE_STATUS_URL` is set. */
  configured: boolean;
  /** Why the host's status could not be read. */
  error: string | null;
  /** The host's name for itself, e.g. its cluster. */
  cluster: string | null;
  scheduler: string | null;
  generated_at: number | null;
  /** When the host last read its scheduler's queue; null if never. */
  refreshed_at: number | null;
  started_at: number | null;
  poll_interval_seconds: number | null;
  policy: ModelQueuePolicy | null;
  models: ModelQueueModel[];
  failed_nodes: ModelQueueFailedNode[];
}

/** The on-demand model host's queue, with the batch requests waiting per model. */
export async function getModelQueue(): Promise<ModelQueue> {
  const resp = await fetchWithAuth(API_BASE, '/admin/batch/model-queue');
  return jsonOrThrow<ModelQueue>(resp);
}

// ----------------------------------------------------------------------------
// Lab machines — lab GPUs that run batch work only, and give it up on demand (Admin → Batches)
// ----------------------------------------------------------------------------

/** A gateway route that names a lab machine (`route_metadata.lab_machine` in the catalog). */
export interface LabMachineRoute {
  model_id: string;
  route_id: string;
  base_url: string | null;
  /**
   * Whether batch work may use the route now: both switches and the route's own
   * choice, and only for a model routed with the fixed strategy.
   */
  batch_allowed: boolean;
  /** The choice stored for the route on Admin → Routing; null when none is stored. */
  batch_choice: boolean | null;
}

/** Batch requests of one of the machine's models, on any of the model's routes. */
export interface LabMachineBatch {
  model_id: string;
  /** Waiting to run; null when the gateway could not count them. */
  queued: number | null;
  /** Running now; null when the gateway could not count them. */
  running: number | null;
}

/** One GPU as the machine's proxy reports it: counts only, never who uses it. */
export interface LabProxyGpu {
  /** The host's GPU index. */
  index: number;
  memory_used_mib: number | null;
  memory_total_mib: number | null;
  /** Compute processes on it that are not the proxy's own engines. */
  foreign_processes: number;
  /** Whether a lab member's hold file keeps batch engines off it. */
  held: boolean;
  /** Since when the proxy has seen it with no other process and no hold (ISO 8601); null if not. */
  clean_since: string | null;
}

/** Why the proxy stopped a batch engine, and when. */
export interface LabProxyPreemption {
  reason: string;
  /** ISO 8601, or epoch seconds. */
  at: string | number | null;
}

/** One engine (model server) the proxy runs or can start. */
export interface LabProxyBackend {
  model: string;
  /** A batch engine, which gives its GPUs up on demand. */
  preemptible: boolean;
  /** Usually `stopped`, `starting` or `ready`. */
  state: string;
  gpus: number[];
  in_flight: number;
  /** ISO 8601, or epoch seconds. */
  last_activity: string | number | null;
  preempted: LabProxyPreemption | null;
}

/**
 * The machine proxy's `GET /admin/status`, passed through as it came. The page
 * reads only these fields and checks each one's type, since another host sent it.
 */
export interface LabProxyStatus {
  proxy?: string | null;
  /** Whether the proxy starts batch engines at all. */
  preemptible_enabled?: boolean;
  /** The proxy's clock when it answered (ISO 8601). */
  time?: string | null;
  gpus?: LabProxyGpu[];
  backends?: LabProxyBackend[];
}

export interface LabMachine {
  /** The id routes name in `route_metadata.lab_machine`. */
  id: string;
  label: string | null;
  /** The machine's own switch; batch work runs on it only while the global switch is on too. */
  enabled: boolean;
  /** Whether the gateway has settings for it; a machine only routes name is off. */
  configured: boolean;
  /** The proxy's status address, which the gateway reads with its local key. */
  status_url: string | null;
  routes: LabMachineRoute[];
  batch: LabMachineBatch[];
  /** The proxy's status; null without a status URL or when it could not be read. */
  status: LabProxyStatus | null;
  /** Why the status could not be read. */
  status_error: string | null;
}

export interface LabMachines {
  /** The global switch: whether lab machines run batch work at all. */
  enabled: boolean;
  /** False while the gateway could not read the switches; every machine then counts as off. */
  ready: boolean;
  /** The machines routes name, and those the gateway has settings for. */
  machines: LabMachine[];
}

/** Whether the gateway could tell one machine's proxy that its switch changed. */
export interface LabMachineProxySync {
  machine: string;
  ok: boolean;
  error: string | null;
}

/** What a lab machine write answers; the page reads the machines again after it. */
export interface LabMachinesWriteResult {
  /** One entry per machine whose batch work started or stopped and that has a status URL. */
  proxy_sync?: LabMachineProxySync[];
}

/** The settings a lab machine is saved with. */
export interface LabMachineSettings {
  enabled: boolean;
  label: string | null;
  status_url: string | null;
}

const LAB_MACHINES = '/admin/batch/lab-machines';

/** The lab machines with their switches, routes, batch requests and live proxy status. */
export async function getLabMachines(): Promise<LabMachines> {
  const resp = await fetchWithAuth(API_BASE, LAB_MACHINES);
  return jsonOrThrow<LabMachines>(resp);
}

/** Turn batch work on lab machines on or off, for every machine at once. */
export async function setLabMachinesEnabled(enabled: boolean): Promise<LabMachinesWriteResult> {
  const resp = await fetchWithAuth(API_BASE, LAB_MACHINES, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ enabled }),
  });
  return jsonOrThrow<LabMachinesWriteResult>(resp);
}

/** Save one machine's settings, creating them if it has none. */
export async function saveLabMachine(
  machineId: string,
  settings: LabMachineSettings,
): Promise<LabMachinesWriteResult> {
  const resp = await fetchWithAuth(API_BASE, `${LAB_MACHINES}/${encodeURIComponent(machineId)}`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(settings),
  });
  return jsonOrThrow<LabMachinesWriteResult>(resp);
}

/** Remove one machine's settings, which turns it off. */
export async function deleteLabMachine(machineId: string): Promise<LabMachinesWriteResult> {
  const resp = await fetchWithAuth(API_BASE, `${LAB_MACHINES}/${encodeURIComponent(machineId)}`, {
    method: 'DELETE',
  });
  return jsonOrThrow<LabMachinesWriteResult>(resp);
}
