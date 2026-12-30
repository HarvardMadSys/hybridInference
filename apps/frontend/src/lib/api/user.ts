import { fetchWithAuth, jsonOrThrow } from './client';
import { config } from '@/config/env';
import type { AccountLocaleChoice } from '@/lib/i18n/choice';
import { sortModelsById } from '@/lib/utils/modelOrder';
import type { OrganizationRef } from './organization';
import type { SsoProviderRef } from './sso';

const API_BASE = config.apiBase;

interface User {
  id: string;
  /** `null` for an account that signs in with a login name instead. */
  email: string | null;
  login_name?: string | null;
  phone?: string | null;
  phone_verified?: boolean;
  has_password?: boolean;
  user_name?: string;
  avatar_url?: string | null;
  role: string;
  status: string;
  email_verified: boolean;
  is_admin: boolean;
  created_at: string;
  /** The interface language this account last chose; absent when it never chose. */
  locale?: AccountLocaleChoice | null;
  /**
   * Set only for an account with no password and no verified phone that has an
   * identity at an enabled provider: it confirms sensitive actions there.
   */
  sso_reauth_provider?: SsoProviderRef | null;
  /**
   * The organization the account is a member of, with its role there; `null`
   * for an account in none, and while the deployment has organizations off.
   */
  organization: OrganizationRef | null;
  /**
   * The account signs in through single sign-on only: a member of an
   * organization that is not a platform administrator. It has no password and
   * the gateway refuses to set one.
   */
  sso_only: boolean;
  /**
   * The deployment asks for research consent and the account has not given
   * it, so the console asks before its pages.
   */
  research_consent_required: boolean;
  /** Whether the account's role may use the Playground; absent from an older gateway. */
  playground_access?: boolean | null;
}

interface ApiKeyResponse {
  api_key: string;
  key_prefix: string;
  name?: string | null;
  project_id?: string | null;
  project_name?: string | null;
  warning: string;
  created_at: string;
}

/** One key of the listing, which never carries a full key: `revealApiKey` shows a saved one. */
export interface ApiKeyListItem {
  key_prefix: string;
  key_masked: string;
  /** Whether the key's full value is saved, so that its owner can reveal it. */
  revealable?: boolean;
  /** The owner's label for the key; absent for keys made before keys had names. */
  name?: string | null;
  created_at: string;
  last_used_at?: string | null;
  status: string;
  /** What requests with this key cost on the current UTC day and month. */
  spent_today_usd?: number;
  spent_month_usd?: number;
  /** The key's own limits; null or absent is no limit at the key. */
  budget_daily_usd?: number | null;
  budget_monthly_usd?: number | null;
  /** Model ids the key may call; null or absent is every model the account may use. */
  allowed_models?: string[] | null;
  /** The project the key belongs to. */
  project_id?: string | null;
  project_name?: string | null;
  /** The ledger currency of the native amounts below. */
  currency?: 'USD' | 'CNY';
  /** The same spend and limits in `currency`; the `*_usd` fields stay USD. */
  spent_today?: number;
  spent_month?: number;
  budget_daily?: number | null;
  budget_monthly?: number | null;
}

interface ApiKeyListResponse {
  keys: ApiKeyListItem[];
}

interface ApiKeyRevealResponse {
  key_prefix: string;
  api_key: string;
}

/** Settings to change on a key: a field left out is unchanged, `null` clears it. */
export interface ApiKeyUpdate {
  name?: string | null;
  budget_daily_usd?: number | null;
  budget_monthly_usd?: number | null;
  /** A budget in the ledger `currency`, sent instead of its `*_usd` field. */
  budget_daily?: number | null;
  budget_monthly?: number | null;
  currency?: 'USD' | 'CNY';
  allowed_models?: string[] | null;
}

interface ApiKeyUpdateResponse {
  key_prefix: string;
  name?: string | null;
  budget_daily_usd?: number | null;
  budget_monthly_usd?: number | null;
  allowed_models?: string[] | null;
  currency?: 'USD' | 'CNY';
  budget_daily?: number | null;
  budget_monthly?: number | null;
}

interface ApiKeyRegenerateResponse {
  api_key: string;
  key_prefix: string;
  old_key_prefix: string;
  warning: string;
}

interface ApiKeyDeleteResponse {
  key_prefix: string;
  status: string;
  message: string;
}

interface UsageStats {
  currency?: 'USD' | 'CNY';
  period: 'today' | 'month' | 'all';
  quota: {
    currency?: 'USD' | 'CNY';
    has_key: boolean;
    daily_limit?: number;
    daily_limit_usd?: number;
    monthly_limit?: number;
    monthly_limit_usd?: number;
    spent_today?: number;
    spent_today_usd?: number;
    spent_month?: number;
    spent_month_usd?: number;
    remaining_today?: number;
    remaining_today_usd?: number;
    max_concurrency?: number;
    reset_at?: string | null;
    reset_timezone?: string;
    contact_email?: string;
    /** The deployment's SITE_QUOTA_NOTE, empty when it has none. */
    quota_note?: string;
    increase_request_message?: string;
  };
  usage: {
    currency?: 'USD' | 'CNY';
    requests: number;
    prompt_tokens: number;
    completion_tokens: number;
    /** Input tokens served from the prompt cache; part of `prompt_tokens`. */
    cache_read_tokens: number;
    /** Input tokens written to the prompt cache; part of `prompt_tokens`. */
    cache_write_tokens: number;
    /**
     * Reasoning tokens; some providers already count them in `completion_tokens`.
     * Summed over the requests whose upstream reported a count; null when none did.
     */
    reasoning_tokens: number | null;
    /** How many of `requests` reported a reasoning count; fewer means a partial sum. */
    reasoning_tokens_known_requests: number;
    cost?: number;
    cost_usd: number;
  };
}

export interface ModelCatalogItem {
  currency?: 'USD' | 'CNY';
  id: string;
  name: string;
  object: 'model';
  created: number;
  owned_by: string;
  input_modalities: string[];
  output_modalities: string[];
  quantization: string;
  context_length: number;
  max_output_length: number;
  pricing: Record<string, string>;
  prices?: Record<string, string>;
  supported_sampling_parameters: string[];
  supported_features: string[];
  openrouter?: Record<string, unknown> | null;
}

interface ModelCatalogResponse {
  currency?: 'USD' | 'CNY';
  object: 'list';
  data: ModelCatalogItem[];
}

export async function getMe(): Promise<User> {
  const resp = await fetchWithAuth(API_BASE, '/user/me');
  return jsonOrThrow<User>(resp);
}

/**
 * Store the account's interface language.
 *
 * `chosenAt` is passed only when the choice was made earlier, signed out, and
 * is being carried into the account; the server takes the current time
 * otherwise, and never a time later than its own clock.
 */
export async function updateLocalePreference(
  locale: string,
  chosenAt?: number,
): Promise<AccountLocaleChoice> {
  const resp = await fetchWithAuth(API_BASE, '/user/preferences/locale', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(
      chosenAt === undefined ? { locale } : { locale, chosen_at: new Date(chosenAt).toISOString() },
    ),
  });
  return jsonOrThrow<AccountLocaleChoice>(resp);
}

export async function getModels(): Promise<ModelCatalogResponse> {
  const resp = await fetchWithAuth(API_BASE, '/user/models');
  const catalog = await jsonOrThrow<ModelCatalogResponse>(resp);
  return { ...catalog, data: sortModelsById(catalog.data ?? []) };
}

/** Create another key for the account; `name` labels it and may be omitted. */
export async function createApiKey(
  name?: string | null,
  projectId?: string | null,
): Promise<ApiKeyResponse> {
  const resp = await fetchWithAuth(API_BASE, '/user/api-keys', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name: name ?? null, project_id: projectId ?? null }),
  });
  return jsonOrThrow<ApiKeyResponse>(resp);
}

/** Change a key's name or limits; only the fields given change. */
export async function updateApiKey(
  keyPrefix: string,
  changes: ApiKeyUpdate,
): Promise<ApiKeyUpdateResponse> {
  const resp = await fetchWithAuth(API_BASE, `/user/api-keys/${encodeURIComponent(keyPrefix)}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(changes),
  });
  return jsonOrThrow<ApiKeyUpdateResponse>(resp);
}

/** Relabel a key; a blank name clears it. */
export async function renameApiKey(
  keyPrefix: string,
  name: string | null,
): Promise<ApiKeyUpdateResponse> {
  return updateApiKey(keyPrefix, { name });
}

export async function listApiKeys(): Promise<ApiKeyListResponse> {
  const resp = await fetchWithAuth(API_BASE, '/user/api-keys/all');
  return jsonOrThrow<ApiKeyListResponse>(resp);
}

/** Show one saved key in full; each reveal is audited. */
export async function revealApiKey(keyPrefix: string): Promise<ApiKeyRevealResponse> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/user/api-keys/${encodeURIComponent(keyPrefix)}/reveal`,
    { method: 'POST' },
  );
  return jsonOrThrow<ApiKeyRevealResponse>(resp);
}

export async function deleteApiKey(keyPrefix: string): Promise<ApiKeyDeleteResponse> {
  const resp = await fetchWithAuth(API_BASE, `/user/api-keys/${encodeURIComponent(keyPrefix)}`, {
    method: 'DELETE',
  });
  return jsonOrThrow<ApiKeyDeleteResponse>(resp);
}

/** Give an active key a new secret; the old one stops working at once. The key keeps its name, limits and spend. */
export async function regenerateApiKey(keyPrefix: string): Promise<ApiKeyRegenerateResponse> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/user/api-keys/${encodeURIComponent(keyPrefix)}/regenerate`,
    { method: 'POST' },
  );
  return jsonOrThrow<ApiKeyRegenerateResponse>(resp);
}

export async function getUsage(period: 'today' | 'month' | 'all' = 'today'): Promise<UsageStats> {
  // Periods start at 00:00 UTC, when the daily quota resets.
  const params = new URLSearchParams({ period });
  const resp = await fetchWithAuth(API_BASE, `/user/usage?${params.toString()}`);
  return jsonOrThrow<UsageStats>(resp);
}

/** The last 7 or 30 UTC days, today the last. */
export type UsageActivityPeriod = '7d' | '30d';

/** One UTC day of the account's usage, with the figures `/user/usage` reports. */
export interface UsageActivityDay {
  currency?: 'USD' | 'CNY';
  /** The UTC midnight that starts the day. */
  bucket: string;
  requests: number;
  prompt_tokens: number;
  completion_tokens: number;
  cache_read_tokens?: number;
  cache_write_tokens?: number;
  reasoning_tokens?: number | null;
  reasoning_tokens_known_requests?: number;
  cost?: number | null;
  cost_usd: number;
}

/** The totals of a span of days: the figures `/user/usage` reports. */
export interface UsageActivityTotals {
  currency?: 'USD' | 'CNY';
  requests: number;
  prompt_tokens: number;
  completion_tokens: number;
  cache_read_tokens?: number;
  cache_write_tokens?: number;
  reasoning_tokens?: number | null;
  reasoning_tokens_known_requests?: number;
  cost?: number | null;
  cost_usd: number;
}

/** A group of the breakdown's requests: how they ended, and their tokens and cost. */
export interface UsageActivityUsage {
  currency?: 'USD' | 'CNY';
  requests: number;
  /** Ended below status 400. */
  ok: number;
  /** Ended at status 400 or above, model-queued answers excepted. */
  failed: number;
  /** The model was waiting for capacity and nothing ran ("model queued"). */
  queued: number;
  prompt_tokens: number;
  completion_tokens: number;
  /** Input tokens served from the prompt cache; part of `prompt_tokens`. */
  cached_tokens: number;
  cost?: number | null;
  cost_usd: number;
}

/** One model of the breakdown: the requests that asked for it, and how they ended. */
export interface UsageActivityModel extends UsageActivityUsage {
  model_id: string;
  /** Mean latency of the OK requests; null when none recorded one. */
  avg_latency_ms?: number | null;
  /** Mean time to first token of the OK requests that streamed; null for none. */
  avg_ttft_ms?: number | null;
  /** Median latency of the OK requests; null when none recorded one. */
  p50_latency_ms?: number | null;
  /**
   * Median output speed of the OK streams, in tokens a second after the first;
   * null when none decoded long enough to measure one.
   */
  output_tokens_per_sec?: number | null;
}

/** The requests made with one API key, without any, or with keys the account no longer has. */
export interface UsageActivityKey extends UsageActivityUsage {
  source: 'key' | 'no_key' | 'other';
  /** For `source` key: the key's prefix. */
  key_prefix?: string | null;
  name?: string | null;
  /** For `source` key: whether the key is still active. */
  active?: boolean | null;
}

/** How many of the breakdown's failed requests ended with one status. */
export interface UsageActivityFailure {
  status_code: number;
  requests: number;
}

/** How the period's newest requests ended, their speed, and the models and API keys they used. */
export interface UsageActivityBreakdown {
  /** The requests covered: `ok`, `failed` and `queued` add up to it. */
  requests: number;
  ok: number;
  failed: number;
  queued: number;
  /** The most requests a breakdown covers: the period's newest. */
  window: number;
  /** The period had more requests than `window`: the breakdown covers its newest. */
  capped: boolean;
  avg_latency_ms?: number | null;
  avg_ttft_ms?: number | null;
  /** The OK requests' median and 95th percentile latency. */
  p50_latency_ms?: number | null;
  p95_latency_ms?: number | null;
  /** The OK streams' median and 95th percentile time to first token. */
  p50_ttft_ms?: number | null;
  p95_ttft_ms?: number | null;
  /** The highest cost first, then the most requests. */
  models: UsageActivityModel[];
  /** The highest cost first, then the most requests. */
  keys?: UsageActivityKey[];
  /** The failed requests' statuses, the commonest first; model-queued answers are not failures. */
  failures?: UsageActivityFailure[];
}

export interface UsageActivity {
  period: UsageActivityPeriod;
  /** Every UTC day of the period, oldest first, quiet days included. */
  days: UsageActivityDay[];
  /**
   * The totals of as many UTC days before the period, to compare with. Null
   * when the gateway could not read them in time.
   */
  previous?: UsageActivityTotals | null;
  /** Null when the gateway could not read it in time; the days are there all the same. */
  breakdown: UsageActivityBreakdown | null;
}

/** The account's usage day by day over a period, and a breakdown of its requests. */
export async function getUsageActivity(period: UsageActivityPeriod = '7d'): Promise<UsageActivity> {
  const params = new URLSearchParams({ period });
  const resp = await fetchWithAuth(API_BASE, `/user/usage/activity?${params.toString()}`);
  return jsonOrThrow<UsageActivity>(resp);
}

/** How far back the active hours reach: 7, 30 or 90 days up to now. */
export type ActiveHoursPeriod = '7d' | '30d' | '90d';

/** One hour of the week: the requests made at that weekday and hour of the day. */
export interface ActiveHoursCell {
  /** 0 for Monday to 6 for Sunday, in the answer's `timezone`. */
  weekday: number;
  /** The hour of the day, 0 to 23, in the answer's `timezone`. */
  hour: number;
  requests: number;
  /** How many of the window's clock hours at this time of the week had requests. */
  active_hours: number;
}

/** An account's requests by weekday and hour of the day, in one time zone. */
export interface ActiveHours {
  /** How many local dates the window covers, today the last. */
  days: number;
  /** The IANA zone the hours were counted in: the one asked for, or UTC. */
  timezone: string;
  /** The local midnight that starts the window. */
  start: string;
  end: string;
  /** The clock hours the window touches: the most active hours it can have. */
  window_hours: number;
  /** The figures are null when the gateway could not read them in time. */
  requests: number | null;
  /** Clock hours of the window with at least one request. */
  active_hours: number | null;
  /** Local dates of the window with at least one request. */
  active_days: number | null;
  /** The hours of the week that had requests, by weekday then hour. */
  cells: ActiveHoursCell[] | null;
}

/** The browser's own time zone, as an IANA name; UTC when it names none. */
export function browserTimeZone(): string {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
  } catch {
    return 'UTC';
  }
}

/** When the account is active: its requests by weekday and hour, in time zone `tz`. */
export async function getActiveHours(
  period: ActiveHoursPeriod = '30d',
  tz: string = browserTimeZone(),
): Promise<ActiveHours> {
  const params = new URLSearchParams({ period, tz });
  const resp = await fetchWithAuth(API_BASE, `/user/usage/active-hours?${params.toString()}`);
  return jsonOrThrow<ActiveHours>(resp);
}

export async function updateProfile(data: {
  user_name?: string;
  avatar_url?: string | null;
}): Promise<User> {
  const resp = await fetchWithAuth(API_BASE, '/user/profile', {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  });
  return jsonOrThrow<User>(resp);
}

/**
 * Record that the signed-in account consents to research use of its requests,
 * after it agreed to the research terms the console showed it. Keeps an
 * earlier consent's time. Refused (409) while the deployment does not ask.
 */
export async function giveResearchConsent(): Promise<{ research_consent_at: string }> {
  const resp = await fetchWithAuth(API_BASE, '/user/research-consent', { method: 'POST' });
  return jsonOrThrow<{ research_consent_at: string }>(resp);
}

/**
 * Change the password, or set a first one. An account without a password
 * confirms its owner with `phoneCode`, a `set_password` code; one with neither
 * a password nor a phone has confirmed at its identity provider just before,
 * and sends neither.
 */
export async function updatePassword(
  currentPassword: string,
  newPassword: string,
  phoneCode?: string,
): Promise<{ message: string }> {
  const resp = await fetchWithAuth(API_BASE, '/user/change-password', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      old_password: currentPassword,
      new_password: newPassword,
      ...(phoneCode ? { phone_code: phoneCode } : {}),
    }),
  });
  return jsonOrThrow<{ message: string }>(resp);
}

// Recent requests types and API
export interface RecentRequestItem {
  currency?: 'USD' | 'CNY';
  request_id: string;
  model_id: string;
  provider: string;
  timestamp: string;
  status_code?: number | null;
  latency_ms?: number | null;
  ttft_ms?: number | null;
  stream?: boolean | null;
  prompt_tokens?: number | null;
  completion_tokens?: number | null;
  reasoning_tokens?: number | null;
  cache_read_tokens?: number | null;
  cache_write_tokens?: number | null;
  total_tokens?: number | null;
  cost?: number | null;
  cost_usd?: number | null;
  error?: string | null;
  /**
   * The upstream answered "model queued" (a 503): the model was waiting for
   * capacity and nothing ran. `error` is scrubbed and no longer says so.
   */
  model_queued?: boolean;
  routewise?: RouteWiseDecision | null;
  // "embedding" for /v1/embeddings traffic; null/undefined implies a
  // chat/completion request.
  request_type?: string | null;
  /** The account's key the request was made with, when it was attributed to one. */
  key_prefix?: string | null;
}

/**
 * What a user's request log shows of the RouteWise decision that served a
 * request: the kind of provider it chose and whether a hedge's backup won. The
 * rest of the decision (endpoint ids, candidates, failed attempts, the provider
 * accounts' state) says how the deployment is built, and only operators see it
 * (`AdminRouteWiseDecision`).
 */
export interface RouteWiseDecision {
  selected_provider_type?: 'on_demand' | 'quota' | 'concurrency' | null;
  backup_won?: boolean | null;
}

interface RecentRequestsResponse {
  currency?: 'USD' | 'CNY';
  requests: RecentRequestItem[];
  total: number;
  /** The account has requests older than the ones listed; `total` is a lower bound. */
  total_capped?: boolean;
  limit: number;
  offset: number;
}

export async function getRecentRequests(
  limit: number = 50,
  offset: number = 0,
  keyPrefix?: string,
): Promise<RecentRequestsResponse> {
  const params = new URLSearchParams({ limit: String(limit), offset: String(offset) });
  if (keyPrefix) params.set('key_prefix', keyPrefix);
  const resp = await fetchWithAuth(API_BASE, `/user/recent-requests?${params.toString()}`);
  return jsonOrThrow<RecentRequestsResponse>(resp);
}

export interface Project {
  id: string;
  name: string;
  description?: string | null;
  is_default: boolean;
  budget_daily_usd?: number | null;
  budget_monthly_usd?: number | null;
  allowed_models?: string[] | null;
  max_concurrent_requests?: number | null;
  spent_today_usd: number;
  spent_month_usd: number;
  created_at: string;
  /** The ledger currency of the native amounts below, on a non-USD ledger. */
  currency?: 'USD' | 'CNY';
  /** The same budgets and spend in `currency`; the `*_usd` fields stay USD. */
  budget_daily?: number | null;
  budget_monthly?: number | null;
  spent_today?: number;
  spent_month?: number;
}

/**
 * Settings to change on a project: a field left out is unchanged, `null` clears it.
 * A budget is sent either as `budget_*_usd` or, on a non-USD ledger, as the
 * native `budget_*` with its `currency`, never both.
 */
export interface ProjectUpdate {
  name?: string;
  description?: string | null;
  budget_daily_usd?: number | null;
  budget_monthly_usd?: number | null;
  budget_daily?: number | null;
  budget_monthly?: number | null;
  currency?: 'USD' | 'CNY';
  allowed_models?: string[] | null;
  max_concurrent_requests?: number | null;
}

export interface ProjectCreate extends ProjectUpdate {
  name: string;
}

export async function listProjects(): Promise<Project[]> {
  const resp = await fetchWithAuth(API_BASE, '/user/projects');
  return jsonOrThrow<Project[]>(resp);
}

export async function createProject(body: ProjectCreate): Promise<Project> {
  const resp = await fetchWithAuth(API_BASE, '/user/projects', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  return jsonOrThrow<Project>(resp);
}

export async function updateProject(projectId: string, changes: ProjectUpdate): Promise<Project> {
  const resp = await fetchWithAuth(API_BASE, `/user/projects/${encodeURIComponent(projectId)}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(changes),
  });
  return jsonOrThrow<Project>(resp);
}

export async function archiveProject(
  projectId: string,
): Promise<{ project_id: string; archived_at: string; keys_revoked: number }> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/user/projects/${encodeURIComponent(projectId)}/archive`,
    { method: 'POST' },
  );
  return jsonOrThrow(resp);
}
