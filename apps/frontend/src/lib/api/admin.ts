import { fetchWithAuth, jsonOrThrow } from './client';
import { readJson } from './detail';
import { config } from '@/config/env';
import type {
  CostHistoryPoint,
  QuotaStateFilter,
  UsersSummary,
} from '@/app/dashboard/admin/users/types';
import type { ActiveHours, ApiKeyListItem, Project } from './user';
import { browserTimeZone } from './user';
import type { OrganizationRef } from './organization';

const API_BASE = config.apiBase;

// ========================================
// User Management
// ========================================

export interface AdminUser {
  currency?: 'USD' | 'CNY';
  /** The organization the account is a member of, and its role there. */
  organization: OrganizationRef | null;
  id: string;
  /** `null` for an account that signs in with a login name instead. */
  email: string | null;
  login_name?: string | null;
  phone?: string | null;
  user_name: string | null;
  role: string;
  status: string;
  email_verified: boolean;
  /** A key-only account an administrator created. */
  is_service_account: boolean;
  approval_note: string | null;
  reviewed_at: string | null;
  reviewed_by: string | null;
  signup_reason: string | null;
  admin_note: string | null;
  created_at: string;
  last_login_at: string | null;
  has_key: boolean;
  key_prefix: string | null;
  key_status: string | null;
  usage_today?: number;
  usage_today_usd: number;
  usage_month?: number;
  usage_month_usd: number;
  usage_alltime?: number;
  usage_alltime_usd: number;
  usage_alltime_requests: number | null;
  usage_alltime_tokens: number | null;
  /**
   * All-time input, output and prompt-cache read token sums: null when the
   * list was asked for without its usage totals.
   */
  usage_alltime_prompt_tokens: number | null;
  usage_alltime_completion_tokens: number | null;
  usage_alltime_cache_read_tokens: number | null;
  /** The user tags that apply to the account. */
  tags: string[];
}

type UserSortBy =
  | 'created'
  | 'cost_today'
  | 'cost_month'
  | 'cost_alltime'
  | 'last_login'
  | 'requests'
  | 'tokens';

interface StatusCounts {
  all: number;
  pending_approval: number;
  active: number;
  suspended: number;
  rejected: number;
  deleted: number;
}

export interface UserRoleCounts {
  free: number;
  pro: number;
  internal: number;
  admin: number;
}

interface ListUsersResponse {
  currency?: 'USD' | 'CNY';
  total: number;
  users: AdminUser[];
  status_counts: StatusCounts;
  role_counts: UserRoleCounts;
  /** Service accounts, unfiltered. */
  service_account_count: number;
}

interface ApproveRejectResponse {
  user_id: string;
  email: string | null;
  phone?: string | null;
  status: string;
  message: string;
}

interface ListUsersOptions {
  currency?: 'USD' | 'CNY';
  status?: string;
  search?: string;
  sortBy?: UserSortBy;
  limit?: number;
  offset?: number;
  minCostToday?: number;
  minCostMonth?: number;
  quotaState?: QuotaStateFilter;
  provider?: string;
  activeWithinHours?: number;
  anomaly?: boolean;
  /** The members of one organization, or `none` for the accounts that have none. */
  organizationId?: string;
  includeUsageTotals?: boolean;
  /** Only the users a user tag applies to. */
  tag?: string;
  /** Only accounts in this tier. */
  role?: 'free' | 'pro' | 'internal' | 'admin';
  /** Only service accounts. */
  serviceAccount?: boolean;
}

export async function listUsers(opts: ListUsersOptions = {}): Promise<ListUsersResponse> {
  const params = new URLSearchParams();
  if (opts.status) params.set('status', opts.status);
  if (opts.search) params.set('search', opts.search);
  if (opts.sortBy) params.set('sort_by', opts.sortBy);
  params.set('limit', String(opts.limit ?? 100));
  params.set('offset', String(opts.offset ?? 0));
  if (opts.currency) params.set('currency', opts.currency);
  if (opts.minCostToday !== undefined) params.set('min_cost_today', String(opts.minCostToday));
  if (opts.minCostMonth !== undefined) params.set('min_cost_month', String(opts.minCostMonth));
  if (opts.quotaState) params.set('quota_state', opts.quotaState);
  if (opts.provider) params.set('provider', opts.provider);
  if (opts.activeWithinHours !== undefined) {
    params.set('active_within_hours', String(opts.activeWithinHours));
  }
  if (opts.anomaly !== undefined) params.set('anomaly', String(opts.anomaly));
  if (opts.organizationId) params.set('organization_id', opts.organizationId);
  if (opts.includeUsageTotals !== undefined) {
    params.set('include_usage_totals', String(opts.includeUsageTotals));
  }
  if (opts.tag) params.set('tag', opts.tag);
  if (opts.role) params.set('role', opts.role);
  if (opts.serviceAccount !== undefined) {
    params.set('service_account', String(opts.serviceAccount));
  }
  const resp = await fetchWithAuth(API_BASE, `/admin/users?${params.toString()}`);
  return jsonOrThrow<ListUsersResponse>(resp);
}

// ========================================
// Users cost-history + summary (new in admin Users redesign)
// ========================================

interface BulkCostHistoryResponse {
  currency?: 'USD' | 'CNY';
  days: number;
  histories: Record<string, CostHistoryPoint[]>;
}

export async function getBulkCostHistory(
  userIds: string[],
  days = 7,
): Promise<BulkCostHistoryResponse> {
  if (userIds.length === 0) return { days, histories: {} };
  const params = new URLSearchParams({
    user_ids: userIds.join(','),
    days: String(days),
  });
  const resp = await fetchWithAuth(API_BASE, `/admin/users/cost-history?${params.toString()}`);
  return jsonOrThrow<BulkCostHistoryResponse>(resp);
}

export interface UserFilterProvider {
  provider: string;
  display_name: string;
  /** Seen in api_logs within the provider filter's 30-day window. */
  in_logs: boolean;
  /** Present in the live routing table. */
  routable: boolean;
}

interface ListUserFilterProvidersResponse {
  providers: UserFilterProvider[];
}

/** Providers the Users tab's filter can select: the 30-day log window plus the routing table. */
export async function getUserFilterProviders(): Promise<ListUserFilterProvidersResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/users/providers');
  return jsonOrThrow<ListUserFilterProvidersResponse>(resp);
}

export async function getUsersSummary(): Promise<UsersSummary> {
  const resp = await fetchWithAuth(API_BASE, '/admin/users/summary');
  return jsonOrThrow<UsersSummary>(resp);
}

/** A service account created by an administrator: key-only, no sign-in. */
export interface CreateServiceAccountData {
  name: string;
  login_name?: string;
  role?: 'free' | 'pro' | 'internal';
  password?: string;
}

export interface CreateServiceAccountResponse {
  user_id: string;
  login_name: string;
  name: string;
  role: string;
  /** Plaintext API key, returned only by this creation call. */
  api_key: string;
  key_prefix: string;
  warning: string;
}

export async function createServiceAccount(
  data: CreateServiceAccountData,
): Promise<CreateServiceAccountResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/service-accounts', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  });
  return jsonOrThrow<CreateServiceAccountResponse>(resp);
}

export interface RotateServiceAccountKeyResponse {
  user_id: string;
  /** The new plaintext API key, returned only by this call. */
  api_key: string;
  key_prefix: string;
  /** The prefix of the secret that stopped working. */
  old_key_prefix: string;
  warning: string;
}

/**
 * Give a service account's active key a new secret. The key keeps its limits
 * and history; the old secret stops working at once. Without `keyPrefix` the
 * account's only active key is rotated.
 */
export async function rotateServiceAccountKey(
  userId: string,
  { keyPrefix, password }: { keyPrefix?: string | null; password?: string } = {},
): Promise<RotateServiceAccountKeyResponse> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/service-accounts/${encodeURIComponent(userId)}/rotate-key`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        ...(keyPrefix ? { key_prefix: keyPrefix } : {}),
        ...(password ? { password } : {}),
      }),
    },
  );
  return jsonOrThrow<RotateServiceAccountKeyResponse>(resp);
}

/**
 * `password` confirms approving an account that comes back with a role above
 * free (its own, or the admin role an address in ADMIN_EMAILS is given), as
 * giving that role is confirmed; so are reactivating one through `updateUser`
 * and resuming one (`resumeUser`), and every action that takes an
 * administrator away (`rejectUser`, `deleteUser`, `hardDeleteUser`, and
 * suspending or demoting through `updateUser`). It is the signed-in
 * administrator's password, or `''` when a code or a fresh single sign-on
 * confirms instead. Sent only when given; the gateway asks for it
 * (`ADMIN_CONFIRMATION_REQUIRED`, which `readJson` keeps as the error's code)
 * when the action needs it.
 */
export async function approveUser(
  userId: string,
  note?: string,
  password?: string,
): Promise<ApproveRejectResponse> {
  const resp = await fetchWithAuth(API_BASE, `/admin/users/${encodeURIComponent(userId)}/approve`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      ...(note ? { note } : {}),
      ...(password !== undefined ? { password } : {}),
    }),
  });
  // The gateway's own sentence: the shared mapping reads any 409 (not pending
  // any more, an administrator without an authenticator) as a signup conflict.
  return readJson<ApproveRejectResponse>(resp);
}

/** What a batch approval did with each requested user, in request order. */
export interface BatchApproveUsersResponse {
  approved: { user_id: string; email: string | null; phone?: string | null }[];
  /**
   * Requested users left unchanged: no such account, no longer pending, or one
   * that approving would give a role above free (`needs_confirmation`), which
   * is approved on its own (`approveUser`, confirmed).
   */
  skipped: {
    user_id: string;
    reason: 'not_found' | 'not_pending' | 'needs_confirmation';
    /** The account's status now; null when there is no such account. */
    status: string | null;
  }[];
  message: string;
}

/**
 * Approve several pending users in one request (at most 500). A user that is
 * no longer pending is reported under `skipped` and left as it is.
 */
export async function batchApproveUsers(
  userIds: string[],
  note?: string,
): Promise<BatchApproveUsersResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/users/batch-approve', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(note ? { user_ids: userIds, note } : { user_ids: userIds }),
  });
  return jsonOrThrow<BatchApproveUsersResponse>(resp);
}

/** `password` confirms rejecting an administrator, as in `approveUser`. */
export async function rejectUser(
  userId: string,
  reason: string,
  password?: string,
): Promise<ApproveRejectResponse> {
  const resp = await fetchWithAuth(API_BASE, `/admin/users/${encodeURIComponent(userId)}/reject`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ reason, ...(password !== undefined ? { password } : {}) }),
  });
  // The gateway's own sentence, as in `approveUser`.
  return readJson<ApproveRejectResponse>(resp);
}

// ========================================
// User Detail & Edit
// ========================================

/** One single sign-on identity linked to a user, as an administrator sees it. */
export interface UserSsoIdentity {
  id: string;
  provider_id: string;
  provider_name: string;
  /** The email the identity carried when it was linked. */
  email: string | null;
  linked_at: string;
  last_login_at: string | null;
}

/** An organization as the Users tab names it in its filter. */
export interface AdminOrganization {
  id: string;
  name: string;
}

/**
 * The organizations of the deployment, by their id and name only; none on a
 * deployment that has no organization. Not their members, connections or
 * spend, which `GET /admin/organizations` reads for each of them.
 */
export async function listAdminOrganizations(): Promise<AdminOrganization[]> {
  const resp = await fetchWithAuth(API_BASE, '/admin/organizations/names');
  const body = await jsonOrThrow<{ organizations: AdminOrganization[] }>(resp);
  return body.organizations;
}

export interface UserDetail {
  currency?: 'USD' | 'CNY';
  /** The organization the account is a member of, and its role there. */
  organization: OrganizationRef | null;
  id: string;
  email: string | null;
  login_name?: string | null;
  phone?: string | null;
  user_name: string | null;
  role: string;
  status: string;
  email_verified: boolean;
  created_at: string;
  last_login_at: string | null;
  /** The account has an authenticator app. */
  two_factor_enabled: boolean;
  has_key: boolean;
  key_prefix: string | null;
  quota_daily?: number | null;
  quota_daily_usd: number | null;
  quota_monthly?: number | null;
  quota_monthly_usd: number | null;
  usage_today?: number;
  usage_today_usd: number;
  usage_today_requests: number;
  usage_month?: number;
  usage_month_usd: number;
  usage_month_requests: number;
  // The models of the account's newest requests of the last 30 days, at most
  // a bounded number of them (the gateway's window, 10,000): `models_used_capped`
  // says the account made more than that, the older ones unread.
  models_used: string[];
  models_used_capped?: boolean;
  disabled_models: string[];
  last_request_at: string | null;
  max_concurrent_requests: number | null;
  admin_note: string | null;
  suspension_message: string | null;
  avg_turns: number | null;
  avg_user_turns: number | null;
  ask_question_fraction: number | null;
  /** The identities that can sign in to the account. */
  sso_identities: UserSsoIdentity[];
  /** The account's user-tag memberships, dismissed ones included. */
  tag_memberships: UserTagMembership[];
  /** The limits the account's applied tags hold it to, combined (strictest wins). */
  tag_limits: UserTagLimits;
}

/**
 * Remove another account's mobile number, which signs it in with a code alone:
 * one the owner lost, or one bound from a session that was not theirs. The
 * account's sessions stay. Confirmed like any guarded change: by a recent
 * code, or by `password` when the administrator's own account has no
 * authenticator. 409 for the administrator's own account.
 */
export async function removeUserPhone(
  userId: string,
  password?: string,
): Promise<{ user_id: string; message: string }> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/users/${encodeURIComponent(userId)}/phone/remove`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(password ? { password } : {}),
    },
  );
  return readJson(resp);
}

/**
 * Remove another account's authenticator app and recovery codes, for someone
 * who lost their device. Confirmed like any guarded change: by a recent code,
 * or by `password` when the administrator's own account has no authenticator.
 * 409 for the administrator's own account.
 */
export async function resetUserTwoFactor(
  userId: string,
  password?: string,
): Promise<{ user_id: string; removed: boolean }> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/users/${encodeURIComponent(userId)}/two-factor/reset`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(password ? { password } : {}),
    },
  );
  return readJson(resp);
}

export async function getUserDetail(
  userId: string,
  opts: { includeActivityStats?: boolean } = {},
): Promise<UserDetail> {
  // The all-time activity stats (avg_turns, avg_user_turns,
  // ask_question_fraction) require full-history log scans, so the detail
  // endpoint skips them unless explicitly requested. Ask for them only when the
  // admin opts in, keeping the default row-expand fast.
  const qs = opts.includeActivityStats ? '?include_activity_stats=true' : '';
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/users/${encodeURIComponent(userId)}/detail${qs}`,
  );
  return jsonOrThrow<UserDetail>(resp);
}

/** An account's projects and every key it holds, as an administrator reads them. */
export interface AdminUserProjects {
  projects: Project[];
  keys: ApiKeyListItem[];
}

export async function getUserProjects(userId: string): Promise<AdminUserProjects> {
  const resp = await fetchWithAuth(API_BASE, `/admin/users/${encodeURIComponent(userId)}/projects`);
  return jsonOrThrow<AdminUserProjects>(resp);
}

/**
 * Remove one single sign-on identity from a user's account. Confirmed like any
 * guarded change: by a recent code, or by `password` when the administrator's
 * own account has no authenticator. The admin token cannot stand in for either.
 * The account's sessions and API keys are untouched.
 */
export async function unlinkUserSsoIdentity(
  userId: string,
  identityId: string,
  password?: string,
): Promise<{ message: string }> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/users/${encodeURIComponent(userId)}/sso-identities/${encodeURIComponent(identityId)}/unlink`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(password ? { password } : {}),
    },
  );
  return jsonOrThrow<{ message: string }>(resp);
}

export interface UserUsageTotals {
  requests: number;
  tokens: number;
  /**
   * All-time input, output and prompt-cache read token sums; null while the
   * gateway is storing too many days again to read them. `cache_read_tokens`
   * is the part of `prompt_tokens` read from a cache.
   */
  prompt_tokens: number | null;
  completion_tokens: number | null;
  cache_read_tokens: number | null;
}

export async function getBulkUsageTotals(userIds: string[], signal?: AbortSignal) {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/users/usage-totals?user_ids=${encodeURIComponent(userIds.join(','))}`,
    { signal },
  );
  return jsonOrThrow<{ totals: Record<string, UserUsageTotals> }>(resp);
}

export interface UserTurnAverages {
  avg_turns: number | null;
  avg_user_turns: number | null;
}

interface BulkTurnAveragesResponse {
  averages: Record<string, UserTurnAverages>;
}

export async function getBulkTurnAverages(userIds: string[]): Promise<BulkTurnAveragesResponse> {
  if (userIds.length === 0) return { averages: {} };
  const params = new URLSearchParams({ user_ids: userIds.join(',') });
  const resp = await fetchWithAuth(API_BASE, `/admin/users/turn-averages?${params.toString()}`);
  return jsonOrThrow<BulkTurnAveragesResponse>(resp);
}

export interface UserAskQuestionFraction {
  ask_question_fraction: number | null;
  n_requests: number;
  n_ask_requests: number;
}

interface BulkAskQuestionFractionsResponse {
  fractions: Record<string, UserAskQuestionFraction>;
}

export async function getBulkAskQuestionFractions(
  userIds: string[],
): Promise<BulkAskQuestionFractionsResponse> {
  if (userIds.length === 0) return { fractions: {} };
  const params = new URLSearchParams({ user_ids: userIds.join(',') });
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/users/ask-question-fractions?${params.toString()}`,
  );
  return jsonOrThrow<BulkAskQuestionFractionsResponse>(resp);
}

// One signal's contribution to a user's automation score. `sub` is the signal's
// automation sub-score in [0,1] (null when the signal was dropped for lack of data).
export interface AutomationSignal {
  sub: number | null;
  weight: number;
  available: boolean;
}

// Per-user human-vs-script automation score. `score` in [0,1]: HIGH means the
// traffic looks script/batch/cron-driven, LOW means an interactive human.
export interface UserAutomationScore {
  user_id: string;
  days: number;
  score: number;
  confidence: number;
  band: string;
  insufficient_data: boolean;
  n_req: number;
  agent_share: number;
  signals: Record<string, AutomationSignal>;
  detail: Record<string, number | null>;
}

interface BulkAutomationScoresResponse {
  days: number;
  scores: Record<string, UserAutomationScore>;
}

export async function getUserAutomationScore(
  userId: string,
  days = 30,
): Promise<UserAutomationScore> {
  const params = new URLSearchParams({ days: String(days) });
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/users/${encodeURIComponent(userId)}/automation-score?${params.toString()}`,
  );
  return jsonOrThrow<UserAutomationScore>(resp);
}

/**
 * When a user is active: their requests of the last `days` days (1 to 90) by
 * weekday and hour, in time zone `tz` (the administrator's own by default).
 */
export async function getUserActiveHours(
  userId: string,
  days = 30,
  tz: string = browserTimeZone(),
): Promise<ActiveHours> {
  const params = new URLSearchParams({ days: String(days), tz });
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/users/${encodeURIComponent(userId)}/active-hours?${params.toString()}`,
  );
  return jsonOrThrow<ActiveHours>(resp);
}

export async function getBulkAutomationScores(
  userIds: string[],
  days = 30,
): Promise<BulkAutomationScoresResponse> {
  if (userIds.length === 0) return { days, scores: {} };
  const params = new URLSearchParams({ user_ids: userIds.join(','), days: String(days) });
  const resp = await fetchWithAuth(API_BASE, `/admin/users/automation-scores?${params.toString()}`);
  return jsonOrThrow<BulkAutomationScoresResponse>(resp);
}

/** One kind of evidence that two accounts may belong to one person. */
export interface DuplicateAccountEvidence {
  kind: string;
  weight: number;
  /** The IPv4 addresses or IPv6 /64s it was seen on; empty for identity and behaviour. */
  addresses: string[];
  detail: string;
}

/** The evidence between one pair of accounts. */
export interface DuplicateAccountLink {
  user_ids: string[];
  weight: number;
  evidence: DuplicateAccountEvidence[];
}

export interface DuplicateAccountMember {
  user_id: string;
  email: string | null;
  login_name: string | null;
  phone: string | null;
  user_name: string | null;
  role: string;
  status: string;
  created_at: string | null;
  /** Requests the account sent in the scan window. */
  requests: number;
}

/** Accounts that may belong to one person; members oldest first, links heaviest first. */
export interface DuplicateAccountGroup {
  score: number;
  user_ids: string[];
  signals: string[];
  /** Only shared addresses, with no timing, identity or behaviour: as often a household or an office. */
  address_only: boolean;
  members: DuplicateAccountMember[];
  links: DuplicateAccountLink[];
}

export interface DuplicateAccountScan {
  days: number;
  since: string;
  accounts_scanned: number;
  shared_addresses: number;
  shared_browsers: number;
  total_groups: number;
  groups: DuplicateAccountGroup[];
  /** Components too large to be one person's, set aside as shared infrastructure. */
  oversized: { user_ids: string[] }[];
}

/**
 * Scan the last `days` days for accounts that may belong to one person. It
 * reads the whole window's request log, so the console runs it on demand.
 */
export async function scanDuplicateAccounts(days = 14): Promise<DuplicateAccountScan> {
  const params = new URLSearchParams({ days: String(days) });
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/users/duplicate-accounts?${params.toString()}`,
  );
  return jsonOrThrow<DuplicateAccountScan>(resp);
}

export interface UpdateUserData {
  currency?: 'USD' | 'CNY';
  role?: string;
  status?: string;
  quota_daily_cost?: number;
  quota_daily_cost_usd?: number;
  quota_monthly_cost?: number;
  quota_monthly_cost_usd?: number;
  disabled_models?: string[];
  max_concurrent_requests?: number | null;
  admin_note?: string | null;
  suspension_message?: string | null;
  /**
   * The signed-in administrator's password: needed to raise `role`, to lower
   * the role of or suspend an administrator, and to reactivate an account that
   * comes back with a role above free (as in `approveUser`), where `''` says a
   * code or a fresh single sign-on confirms instead.
   */
  password?: string;
}

export async function updateUser(
  userId: string,
  data: UpdateUserData,
): Promise<{ user_id: string; updated_fields: string[]; message: string }> {
  const resp = await fetchWithAuth(API_BASE, `/admin/users/${encodeURIComponent(userId)}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  });
  // The gateway's own reason for a refusal ("Cannot demote your own admin
  // role.", an account with no authenticator): the shared mapping would read
  // these 409s as a signup conflict.
  return readJson<{ user_id: string; updated_fields: string[]; message: string }>(resp);
}

/** `password` confirms deleting an administrator, as in `approveUser`. */
export async function deleteUser(
  userId: string,
  reason: string,
  password?: string,
): Promise<ApproveRejectResponse> {
  const resp = await fetchWithAuth(API_BASE, `/admin/users/${encodeURIComponent(userId)}/delete`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ reason, ...(password !== undefined ? { password } : {}) }),
  });
  // The gateway's own sentence, as in `approveUser`.
  return readJson<ApproveRejectResponse>(resp);
}

/** `password` confirms resuming an account with a role above free, as in `approveUser`. */
export async function resumeUser(
  userId: string,
  reason?: string,
  password?: string,
): Promise<ApproveRejectResponse> {
  const resp = await fetchWithAuth(API_BASE, `/admin/users/${encodeURIComponent(userId)}/resume`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      reason: reason ?? null,
      ...(password !== undefined ? { password } : {}),
    }),
  });
  // The gateway's own sentence, as in `approveUser`.
  return readJson<ApproveRejectResponse>(resp);
}

interface HardDeleteUserResponse {
  user_id: string;
  email: string | null;
  phone?: string | null;
  message: string;
}

/** `password` confirms permanently deleting an administrator, as in `approveUser`. */
export async function hardDeleteUser(
  userId: string,
  reason?: string,
  password?: string,
): Promise<HardDeleteUserResponse> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/users/${encodeURIComponent(userId)}/hard-delete`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        confirm: true,
        reason: reason ?? null,
        ...(password !== undefined ? { password } : {}),
      }),
    },
  );
  // The gateway's own sentence, as in `approveUser`.
  return readJson<HardDeleteUserResponse>(resp);
}

// ========================================
// Audit Log
// ========================================

/**
 * Who made a change. `admin` and `user` are signed-in accounts with a stable
 * `actor_id`; `admin_token` is the shared admin token, which names no account;
 * `anonymous` is a registration, `bootstrap` the first-run setup; `service` is
 * another service with a credential of its own, such as the research platform,
 * whose credential the entry's details name.
 */
export type AuditActorType =
  | 'admin'
  | 'user'
  | 'admin_token'
  | 'anonymous'
  | 'bootstrap'
  | 'system'
  | 'service';

/** What a change was made to. The list is open: a newer gateway may add kinds. */
export type AuditTargetType =
  | 'user'
  | 'model'
  | 'provider'
  | 'provider_key'
  | 'setting'
  | 'config'
  | 'alert_type'
  | 'auth_block'
  | 'signup_domain'
  | 'site_update'
  | 'broadcast'
  | (string & {});

export interface AuditLogEntry {
  id: number;
  timestamp: string;
  /**
   * The source as historically recorded, unvalidated: an address, a login or
   * an email. Newer entries carry `source_ip` and may repeat it here.
   */
  admin_ip: string;
  action: string;
  /** Affected user for typed entries; an untyped raw ID on legacy entries. */
  target_user_id: string | null;
  details: Record<string, unknown> | null;
  success: boolean;
  // Null on entries recorded before the gateway stored them: nothing about
  // the actor, target or source is known then.
  actor_type: AuditActorType | null;
  actor_id: string | null;
  /** The trusted request address, or null when unavailable. */
  source_ip: string | null;
  target_type: AuditTargetType | null;
  target_id: string | null;
}

export interface ListAuditLogResponse {
  total: number;
  entries: AuditLogEntry[];
}

export async function listAuditLog(
  action?: string,
  targetUserId?: string,
  limit = 50,
  offset = 0,
): Promise<ListAuditLogResponse> {
  const params = new URLSearchParams();
  if (action) params.set('action', action);
  if (targetUserId) params.set('target_user_id', targetUserId);
  params.set('limit', String(limit));
  params.set('offset', String(offset));
  const resp = await fetchWithAuth(API_BASE, `/admin/audit-log?${params.toString()}`);
  return jsonOrThrow<ListAuditLogResponse>(resp);
}

/** Every distinct action recorded in the audit log, sorted: what the action filter offers. */
export async function listAuditActions(): Promise<string[]> {
  const resp = await fetchWithAuth(API_BASE, '/admin/audit-log/actions');
  const data = await jsonOrThrow<{ actions: string[] }>(resp);
  return data.actions;
}

// ========================================
// Recent Requests (Admin View)
// ========================================

// A client disconnect (status 499 — the caller hung up mid-stream) is counted
// in `client_disconnect_count` and never in `error_count`, so the two can be
// read side by side.
export interface AdminRequestMetricsBucket {
  start_time: string;
  request_count: number;
  success_count: number;
  error_count: number;
  client_disconnect_count: number;
  avg_latency_ms?: number | null;
  // The batch worker's requests in the bucket, and how many failed, whatever
  // `source` the counts above are of.
  batch_request_count: number;
  batch_error_count: number;
}

export interface AdminRequestMetricsWindow {
  key: string;
  label: string;
  window_minutes: number;
  bucket_minutes: number;
  total_requests: number;
  success_requests: number;
  error_requests: number;
  client_disconnect_requests: number;
  avg_latency_ms?: number | null;
  batch_requests: number;
  batch_error_requests: number;
  buckets: AdminRequestMetricsBucket[];
}

interface AdminRequestMetricsResponse {
  generated_at: string;
  // Whose requests the counts count.
  source: RequestSource | 'all';
  windows: AdminRequestMetricsWindow[];
}

export async function getRequestMetrics(
  // Whose requests to count; the batch worker's are reported beside them in
  // every bucket either way. Omitted: every request.
  source?: RequestSource,
): Promise<AdminRequestMetricsResponse> {
  const query = source ? `?${new URLSearchParams({ source }).toString()}` : '';
  const resp = await fetchWithAuth(API_BASE, `/admin/request-metrics${query}`);
  return jsonOrThrow<AdminRequestMetricsResponse>(resp);
}

// ----------------------------------------------------------------------------
// Performance metrics — prompt/response length, TTFT, Throughput distributions
// ----------------------------------------------------------------------------

export interface AdminHistogramBucket {
  lower_bound: number;
  upper_bound: number | null;
  count: number;
}

export interface AdminMetricDistribution {
  count: number;
  mean: number | null;
  min: number | null;
  max: number | null;
  p50: number | null;
  p90: number | null;
  p95: number | null;
  p99: number | null;
  histogram: AdminHistogramBucket[];
}

export interface AdminPerformanceMetricsWindow {
  key: string;
  label: string;
  window_minutes: number;
  prompt_tokens: AdminMetricDistribution;
  completion_tokens: AdminMetricDistribution;
  ttft_ms: AdminMetricDistribution;
  throughput_tps: AdminMetricDistribution;
}

interface AdminPerformanceMetricsResponse {
  /** When the server computed these; null while its first computation runs. */
  generated_at: string | null;
  windows: AdminPerformanceMetricsWindow[];
  /** The server is computing new ones; ask again to get them. */
  refreshing: boolean;
  /** Why the last computation failed, if none has succeeded since. */
  refresh_error?: string | null;
}

export async function getPerformanceMetrics({
  refresh = false,
}: { refresh?: boolean } = {}): Promise<AdminPerformanceMetricsResponse> {
  const resp = await fetchWithAuth(
    API_BASE,
    refresh ? '/admin/performance-metrics?refresh=true' : '/admin/performance-metrics',
  );
  return jsonOrThrow<AdminPerformanceMetricsResponse>(resp);
}

// ----------------------------------------------------------------------------
// TTFT vs input length scatter — last 1000 successful streaming requests/model
// ----------------------------------------------------------------------------

export interface AdminTtftScatterPoint {
  prompt_tokens: number;
  ttft_ms: number;
  cache_hit: boolean | null;
  timestamp: string;
}

export interface AdminTtftScatterModel {
  model_id: string;
  provider: string;
  points: AdminTtftScatterPoint[];
}

interface AdminTtftScatterResponse {
  /** When the server computed this scatter; null while its first computation runs. */
  generated_at: string | null;
  models: AdminTtftScatterModel[];
  /** The server is computing a new one; ask again to get it. */
  refreshing: boolean;
  /** Why the last computation failed, if none has succeeded since. */
  refresh_error?: string | null;
}

/**
 * The TTFT scatter; with `provider`, only that provider's series (every
 * provider's together run to megabytes).
 */
export async function getTtftScatter({
  provider,
}: { provider?: string } = {}): Promise<AdminTtftScatterResponse> {
  const params = new URLSearchParams();
  if (provider !== undefined) params.set('provider', provider);
  const query = params.toString();
  const resp = await fetchWithAuth(
    API_BASE,
    query ? `/admin/ttft-scatter?${query}` : '/admin/ttft-scatter',
  );
  return jsonOrThrow<AdminTtftScatterResponse>(resp);
}

export interface AdminRecentRequestItem {
  currency?: 'USD' | 'CNY';
  request_id: string;
  user_id: string | null;
  user_name?: string | null;
  user_email?: string | null;
  user_ip?: string | null;
  peer_ip?: string | null;
  ip_source?: string | null;
  x_forwarded_for?: string | null;
  user_agent?: string | null;
  // Inbound HTTP Referer header (metadata->>'referer'); which site/app origin
  // drove the request. Null when the client sent no Referer.
  referer?: string | null;
  // Calling agent's self-declared name, parsed backend-side from the system
  // prompt's "You are <Name>" opener. Preferred over user_agent for the client
  // column when present.
  agent?: string | null;
  // Which conversation the request belongs to, as the client declared it
  // (X-Session-ID, an agent session header, or a session carried in the
  // request body).
  session_id?: string | null;
  // Where that value was read from ("x-session-id", "session-id",
  // "metadata.session_id", "metadata.user_id", ...). A session read out of a
  // client's composite user id is a weaker claim than one declared under the
  // gateway's own header, so the UI shows which it was.
  session_id_source?: string | null;
  request_surface?: string | null;
  model_id: string;
  provider: string;
  timestamp: string;
  status_code?: number | null;
  latency_ms?: number | null;
  ttft_ms?: number | null;
  decode_throughput_tps?: number | null;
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
  routewise?: AdminRouteWiseDecision | null;
  // "embedding" for /v1/embeddings traffic; null/undefined implies a
  // chat/completion request.
  request_type?: string | null;
  // State of the credential a caller presented on a row the gateway identified
  // but never authenticated — an `ip_blocked` rejection, refused ahead of the
  // key check. `'active'` means a live key was presented; `'revoked'`,
  // `'expired'` and the `user_<status>` values mean a dead one was, and
  // repairing it will not lift the block. Null on normally authenticated rows.
  credential_state?: string | null;
  // The account that key belongs to, when the caller was identified without
  // being authenticated. Deliberately not `user_id`: a dead key proves whose
  // key it was, not who made the request, and `user_id` is what the rest of the
  // console counts as that user's own activity. Null when `user_id` is set.
  credential_owner_id?: string | null;
  // How the gateway ended the stream (`metadata.terminal_state`). Only its
  // cancellation path sets it, so `'client_disconnect'` — not the bare 499 —
  // is what identifies a caller that hung up: an upstream provider can answer
  // 499 too, and that row is a real failure.
  terminal_state?: string | null;
  // Conversation shape derived from the stored request payload's messages
  // array. null when the payload is absent or not a chat request.
  num_turns?: number | null;
  num_user_turns?: number | null;
  num_tool_calls?: number | null;
  // The batch whose worker ran this request (`api_logs.batch_job_id`); null
  // for a request a caller made directly.
  batch_job_id: string | null;
}

// Per-request RouteWise decision blob. The backend passes the raw persisted
// `metadata->'routewise'` dict straight through (see
// apps/backend/serving/servers/routers/admin/metrics.py and
// apps/backend/routing/routewise/router.py `_decision_metadata`), so the real
// field names differ from the older narrow shape below. Every field is optional
// because older rows and error paths may omit any of them. The first group is
// kept for backward compatibility with existing consumers (e.g.
// lib/utils/routewise.ts); the second group mirrors the real persisted keys used
// by the RouteWise decisions panel.
export interface AdminRouteWiseDecision {
  currency?: 'USD' | 'CNY';
  // --- legacy / compatibility fields (do not remove) ---
  selected_provider_type?: string | null;
  selected_provider?: string | null;
  selected_endpoint_id?: string | null;
  hedging_triggered?: boolean | null;
  hedge_backup_provider?: string | null;
  hedge_backup_endpoint_id?: string | null;
  backup_won?: boolean | null;
  // --- raw persisted metadata fields ---
  candidate_costs?: Record<string, number>;
  candidate_costs_usd?: Record<string, number>;
  candidate_mean_ttft_sec?: Record<string, number>;
  candidate_provider_types?: Record<string, string>;
  candidate_mean_ttft_sources?: Record<string, string>;
  candidate_quota_remaining?: Record<string, number>;
  lp_weights?: Record<string, number>;
  lp_status?: string | null;
  budget?: number | null;
  budget_usd?: number | null;
  selected_endpoint?: string | null;
  final_endpoint?: string | null;
  final_provider_type?: string | null;
  hedged?: boolean | null;
  hedge_winner?: string | null;
  backup_provider?: string | null;
  fallback_attempts?: number | null;
}

export interface AdminRecentRequestsResponse {
  currency?: 'USD' | 'CNY';
  requests: AdminRecentRequestItem[];
  // Every matching row when `total_exact`. Otherwise counting them took longer
  // than the backend allows, and this is the rows through this page: a lower
  // bound.
  total: number;
  total_exact: boolean;
  // Whether a row exists past this page, whatever `total` says.
  has_more: boolean;
  limit: number;
  offset: number;
}

// Which outcome class of requests to list. `errors` is every non-2xx/3xx or
// errored row — client disconnects (status 499, the caller hung up mid-stream)
// included. The other two split that set so a burst of disconnects can be read
// on its own, or kept out of the way while triaging real failures.
// `model_queued` is an on-demand model's upstream answering that the model waits
// for capacity (a 503 whose error starts `UpstreamModelQueued:`). Nothing ran and
// the batch worker retries it with the attempt unspent, so it is in neither
// error class; this lists those rows on their own.
export type RequestOutcome =
  | 'all'
  | 'errors'
  | 'errors_excluding_disconnects'
  | 'client_disconnect'
  | 'model_queued';

// Who ran a logged request. `interactive` is every request a caller made
// directly (API, console, Playground) and is what Recent Requests lists;
// `batch` is the batch worker's, listed under Batches → Request log. The backend
// tells them apart by `api_logs.batch_job_id`.
export type RequestSource = 'interactive' | 'batch';

// The request views' filters on who ran a request: a source, and optionally
// one batch (exact id).
interface RequestSourceFilter {
  source?: RequestSource;
  batchId?: string;
}

function setSourceParams(params: URLSearchParams, filter: RequestSourceFilter = {}): void {
  if (filter.source) params.set('source', filter.source);
  if (filter.batchId) params.set('batch_id', filter.batchId);
}

// The request list's scope: its source filter, and whether the model filter
// names one model exactly (a link to one model's requests) rather than every
// model whose id contains the text, as a typed filter does.
interface RequestListScope extends RequestSourceFilter {
  modelExact?: boolean;
}

// One stretch of time, as ISO 8601 instants: from `start` (inclusive) to `end`
// (exclusive), like a Request volume bar.
export interface RequestWindow {
  start: string;
  end: string;
}

export async function listRecentRequests(
  limit = 50,
  offset = 0,
  userId?: string,
  modelId?: string,
  outcome: RequestOutcome = 'all',
  requestType?: 'chat' | 'embedding',
  days?: number,
  // Exact session id, not a substring: the backend matches it against the
  // indexed api_logs.session_id so pulling one conversation out of the stream
  // is a lookup rather than a scan.
  sessionId?: string,
  // Count the total again instead of reusing the one the backend counted for
  // these filters moments ago. Set by an explicit Refresh, not by paging.
  refresh = false,
  // Interactive or batch requests, or one batch's; and whether `modelId` is
  // matched exactly. Omitted: both sources, and the model as a substring.
  sourceFilter: RequestListScope = {},
  // Only the requests of one stretch (a clicked Request volume bar). The
  // backend widens `days` to reach its start.
  window: RequestWindow | null = null,
  // One account's requests: its exact id, not the substring search `userId`
  // runs over ids, names and emails. The backend reads them through that
  // account's own rows, where the search reads every account's of the lookback.
  accountId?: string,
): Promise<AdminRecentRequestsResponse> {
  const params = new URLSearchParams({ limit: String(limit), offset: String(offset) });
  if (userId) params.set('user_id', userId);
  if (accountId) params.set('account_id', accountId);
  if (modelId) params.set('model_id', modelId);
  if (modelId && sourceFilter.modelExact) params.set('model_exact', 'true');
  if (outcome !== 'all') params.set('outcome', outcome);
  if (requestType) params.set('request_type', requestType);
  if (days != null) params.set('days', String(days));
  if (sessionId) params.set('session_id', sessionId);
  if (refresh) params.set('refresh', 'true');
  setSourceParams(params, sourceFilter);
  if (window) {
    params.set('start_time', window.start);
    params.set('end_time', window.end);
  }
  const resp = await fetchWithAuth(API_BASE, `/admin/recent-requests?${params.toString()}`);
  return jsonOrThrow<AdminRecentRequestsResponse>(resp);
}

// ----------------------------------------------------------------------------
// Per-route performance — TTFT / decode throughput per served (model, endpoint)
// ----------------------------------------------------------------------------

export interface AdminRequestPerfDistribution {
  // Requests the metric was defined on. Lower than the group's request_count
  // when TTFT wasn't recorded, or the decode window was too short to measure.
  count: number;
  mean: number | null;
  p10: number | null;
  p50: number | null;
  p90: number | null;
}

export interface AdminRequestPerfGroup {
  // The *served* model/endpoint (falling back to the requested model and the
  // provider label on rows logged before those columns existed).
  model_id: string;
  endpoint_id: string;
  request_count: number;
  ttft_ms: AdminRequestPerfDistribution;
  decode_throughput_tps: AdminRequestPerfDistribution;
  // The shape of the same requests, in tokens per request. The input counts its
  // cached tokens; the cached part is defined only where the provider reported
  // it.
  prompt_tokens: AdminRequestPerfDistribution;
  cache_read_tokens: AdminRequestPerfDistribution;
  completion_tokens: AdminRequestPerfDistribution;
}

interface AdminRequestPerfBreakdownResponse {
  generated_at: string;
  days: number;
  // The sub-day window in hours when one was asked for (`days` is then 1).
  hours?: number | null;
  groups: AdminRequestPerfGroup[];
  truncated: boolean;
}

export async function getRecentRequestsPerformance({
  days,
  hours,
  userId,
  sessionId,
  modelId,
  requestType,
  source,
  batchId,
  refresh = false,
}: RequestSourceFilter & {
  days?: number;
  // A sub-day window, 1–24 hours; takes precedence over `days`.
  hours?: number;
  userId?: string;
  sessionId?: string;
  modelId?: string;
  requestType?: 'chat' | 'embedding';
  // Bypass the backend's short-lived per-filter cache. Set when the admin
  // explicitly asks for fresh numbers, not on filter changes.
  refresh?: boolean;
} = {}): Promise<AdminRequestPerfBreakdownResponse> {
  const params = new URLSearchParams();
  if (days != null) params.set('days', String(days));
  if (hours != null) params.set('hours', String(hours));
  if (userId) params.set('user_id', userId);
  if (sessionId) params.set('session_id', sessionId);
  if (modelId) params.set('model_id', modelId);
  if (requestType) params.set('request_type', requestType);
  if (refresh) params.set('refresh', 'true');
  setSourceParams(params, { source, batchId });
  const query = params.toString();
  const resp = await fetchWithAuth(
    API_BASE,
    query ? `/admin/recent-requests/performance?${query}` : '/admin/recent-requests/performance',
  );
  return jsonOrThrow<AdminRequestPerfBreakdownResponse>(resp);
}

// ----------------------------------------------------------------------------
// Offloaded requests — requests a model sent to its offload route
// ----------------------------------------------------------------------------

export interface AdminRequestOffloadGroup {
  // The *served* model, as in the performance summary, and the offload route
  // the requests were sent to. A model whose offload route moved during the
  // window has one group per route.
  model_id: string;
  endpoint_id: string;
  request_count: number;
  // Offloaded requests that failed anyway. Client disconnects are not counted.
  failed_count: number;
  // Offloaded requests by the reason their log carries: `queue_wait`,
  // `engine_wait` or `last_resort`. Keyed by string so a reason a newer gateway
  // adds still arrives.
  reasons: Record<string, number>;
  // Every request the model had in the window, under the same filters.
  model_request_count: number;
}

export interface AdminRequestOffloadsResponse {
  generated_at: string;
  days: number;
  // Every offloaded request in the window, groups past the cap included.
  total_offloaded: number;
  groups: AdminRequestOffloadGroup[];
  truncated: boolean;
}

export async function getRecentRequestOffloads({
  days,
  userId,
  sessionId,
  modelId,
  requestType,
  source,
  batchId,
  refresh = false,
}: RequestSourceFilter & {
  days?: number;
  userId?: string;
  sessionId?: string;
  modelId?: string;
  requestType?: 'chat' | 'embedding';
  // Bypass the backend's short-lived per-filter cache, as for the performance
  // summary.
  refresh?: boolean;
} = {}): Promise<AdminRequestOffloadsResponse> {
  const params = new URLSearchParams();
  if (days != null) params.set('days', String(days));
  if (userId) params.set('user_id', userId);
  if (sessionId) params.set('session_id', sessionId);
  if (modelId) params.set('model_id', modelId);
  if (requestType) params.set('request_type', requestType);
  if (refresh) params.set('refresh', 'true');
  setSourceParams(params, { source, batchId });
  const query = params.toString();
  const resp = await fetchWithAuth(
    API_BASE,
    query ? `/admin/recent-requests/offloads?${query}` : '/admin/recent-requests/offloads',
  );
  return jsonOrThrow<AdminRequestOffloadsResponse>(resp);
}

export interface AdminRequestPerfTrendBucket {
  start_time: string;
  request_count: number;
  ttft_ms_mean: number | null;
  ttft_ms_p50: number | null;
  ttft_ms_p90: number | null;
  decode_throughput_tps_mean: number | null;
  decode_throughput_tps_p50: number | null;
  decode_throughput_tps_p90: number | null;
}

export interface AdminRequestPerfTrendSeries {
  model_id: string;
  endpoint_id: string;
  request_count: number;
  // Always the full, evenly spaced grid, oldest first — quiet buckets included,
  // so a gap in traffic renders as a gap rather than a straight line.
  buckets: AdminRequestPerfTrendBucket[];
}

export interface AdminRequestPerfTrendResponse {
  generated_at: string;
  days: number;
  // The sub-day window in hours when one was asked for (`days` is then 1).
  hours?: number | null;
  bucket_minutes: number;
  series: AdminRequestPerfTrendSeries[];
  truncated: boolean;
}

export async function getRecentRequestsPerformanceTrend({
  days,
  hours,
  userId,
  sessionId,
  modelId,
  requestType,
  servedModel,
  servedEndpoint,
  source,
  batchId,
  refresh = false,
}: RequestSourceFilter & {
  days?: number;
  // A sub-day window, 1–24 hours; takes precedence over `days` and buckets
  // finer (5 minutes for an hour, 15 for up to six).
  hours?: number;
  userId?: string;
  sessionId?: string;
  modelId?: string;
  requestType?: 'chat' | 'embedding';
  // The exact served route to chart. Without it the response carries only the
  // busiest routes, so a quiet one the summary still lists would come back
  // empty.
  servedModel?: string;
  servedEndpoint?: string;
  refresh?: boolean;
} = {}): Promise<AdminRequestPerfTrendResponse> {
  const params = new URLSearchParams();
  if (days != null) params.set('days', String(days));
  if (hours != null) params.set('hours', String(hours));
  if (userId) params.set('user_id', userId);
  if (sessionId) params.set('session_id', sessionId);
  if (modelId) params.set('model_id', modelId);
  if (requestType) params.set('request_type', requestType);
  if (servedModel) params.set('served_model', servedModel);
  if (servedEndpoint) params.set('served_endpoint', servedEndpoint);
  if (refresh) params.set('refresh', 'true');
  setSourceParams(params, { source, batchId });
  const query = params.toString();
  const resp = await fetchWithAuth(
    API_BASE,
    query
      ? `/admin/recent-requests/performance/trend?${query}`
      : '/admin/recent-requests/performance/trend',
  );
  return jsonOrThrow<AdminRequestPerfTrendResponse>(resp);
}

interface AdminRecentRequestContentResponse {
  prompt: string | null;
  response: string | null;
  reasoning_content: string | null;
}

export async function getRecentRequestContent(
  requestId: string,
): Promise<AdminRecentRequestContentResponse> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/recent-requests/${encodeURIComponent(requestId)}/content`,
  );
  return jsonOrThrow<AdminRecentRequestContentResponse>(resp);
}

interface ClearErrorRequestsResponse {
  deleted_count: number;
  hours: number;
  message: string;
}

export async function clearErrorRequests(
  hours = 1,
  // Whose errors: `interactive` clears what Recent Requests shows and leaves
  // the batch worker's rows alone. Omitted: every source's.
  source?: RequestSource,
): Promise<ClearErrorRequestsResponse> {
  const params = new URLSearchParams({ hours: String(hours) });
  if (source) params.set('source', source);
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/recent-requests/clear-errors?${params.toString()}`,
    { method: 'POST' },
  );
  return jsonOrThrow<ClearErrorRequestsResponse>(resp);
}

// ========================================
// Analytics
// ========================================

export type AnalyticsPeriod = 'hour' | 'day' | 'week' | 'month';

export interface SparklineBucket {
  start_time: string;
  request_count: number;
}

export interface AnalyticsUserEntry {
  email: string | null;
  login_name?: string | null;
  phone?: string | null;
  user_id: string;
  requests: number;
  fraction: number; // 0.0–1.0 share of user-attributed requests in period
}

export interface AnalyticsBreakdownEntry {
  name: string; // model_id, provider, or "others"
  requests: number;
  fraction: number;
}

interface AnalyticsModelUserEntry {
  email: string | null;
  login_name?: string | null;
  phone?: string | null;
  user_id: string;
  requests: number;
  tokens: number; // prompt + completion tokens for this user + model
  prompt_tokens: number; // prefill tokens, cached ones included
  cache_read_tokens: number; // prefill tokens served from the prompt cache
  completion_tokens: number; // output tokens, reasoning included
}

export interface AnalyticsModelUsers {
  model: string; // model_id
  requests: number; // total signed-in-user requests for this model
  tokens: number; // total signed-in-user tokens for this model
  prompt_tokens: number;
  cache_read_tokens: number;
  completion_tokens: number;
  users: AnalyticsModelUserEntry[];
}

export interface AdminAnalyticsResponse {
  period: AnalyticsPeriod;
  active_users: number;
  // Mean conversation depth per chat request; null when the period has no
  // chat-style requests.
  avg_turns: number | null;
  avg_user_turns: number | null;
  sparkline: SparklineBucket[];
  top_users: AnalyticsUserEntry[];
  by_model: AnalyticsBreakdownEntry[];
  by_provider: AnalyticsBreakdownEntry[];
  by_model_top_users: AnalyticsModelUsers[];
  generated_at: string;
}

export async function getAnalytics(period: AnalyticsPeriod): Promise<AdminAnalyticsResponse> {
  const resp = await fetchWithAuth(API_BASE, `/admin/analytics?period=${period}`);
  return jsonOrThrow<AdminAnalyticsResponse>(resp);
}

// Growth — daily DAU / token series and its fitted slope. Ranged in days rather
// than by AnalyticsPeriod: a daily slope needs weeks of buckets to mean anything.
export type GrowthRange = 30 | 60 | 90;

export interface GrowthPoint {
  day: string; // UTC midnight opening the day
  active_users: number; // distinct signed-in users that day
  new_users: number; // first seen within the requested range on this day
  tokens: number; // prompt + completion, all traffic
  requests: number;
  partial: boolean; // today, still accumulating — excluded from the trends
}

interface GetGrowthAnalyticsOptions {
  signal?: AbortSignal;
}

export interface GrowthTrend {
  slope_per_day: number;
  recent_avg: number;
  previous_avg: number;
  change_pct: number | null; // null when the older half is flat zero
  compare_days: number;
}

export interface AdminGrowthResponse {
  days: number;
  points: GrowthPoint[];
  users_trend: GrowthTrend;
  tokens_trend: GrowthTrend;
  generated_at: string;
}

export async function getGrowthAnalytics(
  days: GrowthRange,
  options: GetGrowthAnalyticsOptions = {},
): Promise<AdminGrowthResponse> {
  const resp = await fetchWithAuth(API_BASE, `/admin/analytics/growth?days=${days}`, {
    signal: options.signal,
  });
  return jsonOrThrow<AdminGrowthResponse>(resp);
}

export type GeoMetric = 'n' | 'tout';

export type GeoBucketRow = [
  countryAlpha3: string,
  continent: string,
  requests: number,
  outputTokens: number,
];

interface GeoIpAttribution {
  label: string;
  url: string;
}

export interface GeoAnalyticsMeta {
  source: string;
  generated_at: string;
  start: string | null;
  hours: number;
  rows_total: number;
  rows_with_ip: number;
  geoip: {
    country: boolean;
    provider: string | null;
    attribution: GeoIpAttribution | null;
  };
  degraded: boolean;
  degraded_reasons: string[];
  unmapped_alpha2: string[];
  notes: string[];
}

export interface GeoHour {
  b: GeoBucketRow[];
}

export interface GeoAnalyticsResponse {
  meta: GeoAnalyticsMeta;
  bucket_cols: ['c', 'cont', 'n', 'tout'];
  hours_index: string[];
  hours: GeoHour[];
}

interface GetGeoAnalyticsOptions {
  days?: 7 | 14 | 30 | 90;
  signal?: AbortSignal;
}

const GEO_BUCKET_COLUMNS: GeoAnalyticsResponse['bucket_cols'] = ['c', 'cont', 'n', 'tout'];

function isGeoRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null;
}

function isGeoStringArray(value: unknown): value is string[] {
  return Array.isArray(value) && value.every((item) => typeof item === 'string');
}

function isGeoBucketRow(value: unknown): value is GeoBucketRow {
  return (
    Array.isArray(value) &&
    value.length === GEO_BUCKET_COLUMNS.length &&
    typeof value[0] === 'string' &&
    typeof value[1] === 'string' &&
    typeof value[2] === 'number' &&
    Number.isFinite(value[2]) &&
    value[2] >= 0 &&
    typeof value[3] === 'number' &&
    Number.isFinite(value[3]) &&
    value[3] >= 0
  );
}

function validateGeoAnalyticsResponse(data: unknown): asserts data is GeoAnalyticsResponse {
  if (
    !isGeoRecord(data) ||
    !isGeoRecord(data.meta) ||
    !isGeoRecord(data.meta.geoip) ||
    !isGeoStringArray(data.hours_index) ||
    !Array.isArray(data.hours) ||
    typeof data.meta.source !== 'string' ||
    typeof data.meta.generated_at !== 'string' ||
    !(data.meta.start === null || typeof data.meta.start === 'string') ||
    typeof data.meta.hours !== 'number' ||
    !Number.isFinite(data.meta.hours) ||
    data.meta.hours < 0 ||
    typeof data.meta.rows_total !== 'number' ||
    !Number.isFinite(data.meta.rows_total) ||
    data.meta.rows_total < 0 ||
    typeof data.meta.rows_with_ip !== 'number' ||
    !Number.isFinite(data.meta.rows_with_ip) ||
    data.meta.rows_with_ip < 0 ||
    typeof data.meta.degraded !== 'boolean' ||
    !isGeoStringArray(data.meta.degraded_reasons) ||
    !isGeoStringArray(data.meta.unmapped_alpha2) ||
    !isGeoStringArray(data.meta.notes) ||
    typeof data.meta.geoip.country !== 'boolean' ||
    !(data.meta.geoip.provider === null || typeof data.meta.geoip.provider === 'string') ||
    !(
      data.meta.geoip.attribution === null ||
      (isGeoRecord(data.meta.geoip.attribution) &&
        typeof data.meta.geoip.attribution.label === 'string' &&
        typeof data.meta.geoip.attribution.url === 'string')
    ) ||
    !data.hours.every(
      (hour) =>
        isGeoRecord(hour) && Array.isArray(hour.b) && hour.b.every((row) => isGeoBucketRow(row)),
    )
  ) {
    throw new Error('The geographic demand response has an invalid structure');
  }
  const bucketColumns = data.bucket_cols;
  if (
    !Array.isArray(bucketColumns) ||
    bucketColumns.length !== GEO_BUCKET_COLUMNS.length ||
    !GEO_BUCKET_COLUMNS.every((column, index) => bucketColumns[index] === column)
  ) {
    throw new Error('The geographic demand response has an invalid bucket column contract');
  }
  if (data.hours_index.length !== data.hours.length || data.meta.hours !== data.hours.length) {
    throw new Error('The geographic demand response has mismatched hourly data');
  }
}

export async function getGeoAnalytics(
  options: GetGeoAnalyticsOptions = {},
): Promise<GeoAnalyticsResponse> {
  const params = new URLSearchParams({ days: String(options.days ?? 14) });
  const resp = await fetchWithAuth(API_BASE, `/admin/analytics/geo?${params.toString()}`, {
    signal: options.signal,
  });
  const data = await jsonOrThrow<unknown>(resp);
  validateGeoAnalyticsResponse(data);
  return data;
}

// ========================================
// Usage Insights (LLM-powered request analysis)
// ========================================

// The analysis provider (API key + model) is configured server-side in Admin →
// Settings; the request only chooses the scope and sample size.
interface UsageInsightsRequest {
  user_id?: string;
  user_email?: string;
  limit?: number;
  max_chars?: number;
}

export interface UsageInsightsResponse {
  analysis: string; // Markdown narrative
  model: string;
  sampled_requests: number;
  scope: string;
  generated_at: string;
}

export async function analyzeUsageInsights(
  req: UsageInsightsRequest = {},
): Promise<UsageInsightsResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/usage-insights/analyze', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(req),
  });
  return jsonOrThrow<UsageInsightsResponse>(resp);
}

// The same random draw Analyze usage sends to the LLM, returned without calling
// the analysis model. Each sample is user-turn text only (not assistant/tool).
export interface UsageInsightsSample {
  timestamp: string | null;
  model_id: string | null;
  provider: string | null;
  user_agent: string | null;
  referer: string | null;
  system_opener: string | null;
  user_messages: string[];
}

export interface UsageInsightsSamplesResponse {
  samples: UsageInsightsSample[];
  sampled_requests: number;
  scope: string;
}

export async function sampleUsageInsights(
  req: UsageInsightsRequest = {},
): Promise<UsageInsightsSamplesResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/usage-insights/samples', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(req),
  });
  return jsonOrThrow<UsageInsightsSamplesResponse>(resp);
}

// Stored analysis-provider config. The raw key is never returned — only whether
// one is set and a masked tail hint.
/** What runs every Usage Insights analysis: this gateway's API or an agent on the host. */
export type UsageInsightsEngine = 'gateway' | 'agent';

export interface UsageInsightsSettings {
  configured: boolean;
  api_key_hint: string | null;
  model: string;
  engine: UsageInsightsEngine;
  agent: string | null;
  /** The agent's model; null for its default. */
  agent_model: string | null;
  /** Whether this deployment has an agent bridge to reach the host's agents. */
  agents_configured: boolean;
  /** The engine as results record it: the model, or `agent:model`. */
  effective: string;
  /** Why the engine cannot run, when it cannot. */
  problem: string | null;
}

interface UsageInsightsSettingsUpdate {
  // Omit api_key to keep the current one; '' clears it; any other value replaces it.
  api_key?: string;
  model?: string;
  engine?: UsageInsightsEngine;
  /** '' clears it. */
  agent?: string;
  /** '' uses the agent's default model. */
  agent_model?: string;
}

/** An agent CLI the host's agent bridge knows about. */
export interface UsageInsightsAgent {
  id: string;
  label: string | null;
  installed: boolean;
  signed_in: boolean;
  version: string | null;
  models: string[];
  default_model: string | null;
  /** Why it cannot run, when it cannot. */
  detail: string | null;
}

export interface UsageInsightsAgents {
  /** False when this deployment has no agent bridge. */
  configured: boolean;
  agents: UsageInsightsAgent[];
  checked_at: string | null;
}

export interface UsageInsightsAgentTestResult {
  agent: string;
  model: string | null;
  ok: boolean;
  latency_ms: number | null;
  reply: string | null;
  error: string | null;
}

/** The agents the host's agent bridge detects; `refresh` re-detects them. */
export async function getUsageInsightsAgents(refresh = false): Promise<UsageInsightsAgents> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/usage-insights/agents${refresh ? '?refresh=true' : ''}`,
  );
  return jsonOrThrow<UsageInsightsAgents>(resp);
}

/** Send each detected agent (or those named) a one-word prompt; no user data. */
export async function testUsageInsightsAgents(
  agents?: string[],
): Promise<UsageInsightsAgentTestResult[]> {
  const resp = await fetchWithAuth(API_BASE, '/admin/usage-insights/agents/test', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(agents ? { agents } : {}),
  });
  return (await jsonOrThrow<{ results: UsageInsightsAgentTestResult[] }>(resp)).results;
}

export async function getUsageInsightsSettings(): Promise<UsageInsightsSettings> {
  const resp = await fetchWithAuth(API_BASE, '/admin/usage-insights/settings');
  return jsonOrThrow<UsageInsightsSettings>(resp);
}

export async function updateUsageInsightsSettings(
  patch: UsageInsightsSettingsUpdate,
): Promise<UsageInsightsSettings> {
  const resp = await fetchWithAuth(API_BASE, '/admin/usage-insights/settings', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(patch),
  });
  return jsonOrThrow<UsageInsightsSettings>(resp);
}

// User portraits: a model-written picture of each account whose UTC-day spend
// reaches a line. Administrators only: an account never sees its own.
export interface UserPortraitStats {
  requests?: number;
  errors?: number;
  prompt_tokens?: number;
  completion_tokens?: number;
  cost_usd?: number;
  /** Requests whose conversation carries tool calls. */
  tool_requests?: number;
  /** The most tool calls any one request's conversation held. */
  max_conversation_tool_calls?: number;
  sessions?: number;
  active_hours?: number;
  first_at?: string | null;
  last_at?: string | null;
  models?: { model: string; requests: number }[];
  clients?: { client: string; requests: number }[];
}

export type UserPortraitRisk = 'none' | 'low' | 'medium' | 'high';

export interface UserPortrait {
  user_id: string;
  email: string | null;
  user_name: string | null;
  day: string;
  status: 'ok' | 'no_content' | 'error';
  stats: UserPortraitStats;
  portrait: string | null;
  summary: string | null;
  topics: string[];
  /** The model's labels for the account itself (not user tags). */
  labels: string[];
  risk: UserPortraitRisk | null;
  concerns: string | null;
  model: string | null;
  sampled_requests: number;
  error: string | null;
  generated_at: string | null;
}

export interface UserPortraitRun {
  day: string;
  started_at: string | null;
  finished_at: string | null;
  users_total: number;
  users_done: number;
  users_failed: number;
  triggered_by: string | null;
  error: string | null;
}

export interface UserPortraitDay {
  day: string;
  run: UserPortraitRun | null;
  portraits: UserPortrait[];
}

export interface UserPortraitSettings {
  enabled: boolean;
  /** An account is portrayed once its spend for the UTC day reaches this (USD). */
  min_daily_cost: number;
  max_users: number;
  model_override: string | null;
  /** What writes the portraits: the model, or `agent:model`. */
  effective_model: string;
  /** Whether the Usage Insights engine can run. */
  api_key_configured: boolean;
  engine?: UsageInsightsEngine;
  /** Why the engine cannot run, when it cannot. */
  engine_problem?: string | null;
}

export interface UserPortraitSettingsUpdate {
  enabled?: boolean;
  min_daily_cost?: number;
  max_users?: number;
  /** '' clears the override, so the Usage Insights model is used. */
  model_override?: string;
}

export async function getUserPortraitSettings(): Promise<UserPortraitSettings> {
  const resp = await fetchWithAuth(API_BASE, '/admin/user-portraits/settings');
  return jsonOrThrow<UserPortraitSettings>(resp);
}

export async function updateUserPortraitSettings(
  patch: UserPortraitSettingsUpdate,
): Promise<UserPortraitSettings> {
  const resp = await fetchWithAuth(API_BASE, '/admin/user-portraits/settings', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(patch),
  });
  return jsonOrThrow<UserPortraitSettings>(resp);
}

export async function listUserPortraitRuns(limit = 30): Promise<UserPortraitRun[]> {
  const resp = await fetchWithAuth(API_BASE, `/admin/user-portraits/runs?limit=${limit}`);
  return jsonOrThrow<UserPortraitRun[]>(resp);
}

/** Every portrait of one UTC day (YYYY-MM-DD); the latest scanned day when omitted. */
export async function getUserPortraitDay(day?: string): Promise<UserPortraitDay> {
  const query = day ? `?day=${encodeURIComponent(day)}` : '';
  const resp = await fetchWithAuth(API_BASE, `/admin/user-portraits${query}`);
  return jsonOrThrow<UserPortraitDay>(resp);
}

export async function getUserPortraitHistory(userId: string, limit = 14): Promise<UserPortrait[]> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/user-portraits/users/${encodeURIComponent(userId)}?limit=${limit}`,
  );
  return jsonOrThrow<UserPortrait[]>(resp);
}

/** One day of an account's portraits, in brief: no texts. */
export interface UserPortraitDaySummary {
  day: string;
  status: UserPortrait['status'];
  risk: UserPortraitRisk | null;
  topics: string[];
  requests: number;
  cost_usd: number;
}

/** Every day the account has a portrait, newest first. */
export async function getUserPortraitDays(userId: string): Promise<UserPortraitDaySummary[]> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/user-portraits/users/${encodeURIComponent(userId)}/days`,
  );
  return jsonOrThrow<UserPortraitDaySummary[]>(resp);
}

/**
 * An account's numbers for the past 30 UTC days. `active_days`, `cost_usd`
 * and `requests` cover every day; the rest come from the days with a portrait.
 * `risk_days` counts the portraits with content at each risk level.
 */
export interface UserPortraitMonthStats {
  active_days: number;
  cost_usd: number;
  requests: number;
  portrayed_days: number;
  risk_days: Partial<Record<UserPortraitRisk, number>>;
  topics: { topic: string; days: number }[];
  models: { model: string; requests: number }[];
}

/** The model-written summary of an account's month, as last written. */
export interface UserPortraitMonthSummary {
  period_start: string;
  period_end: string;
  /** The daily portraits the model read. */
  days: number;
  overview: string;
  summary: string | null;
  risk: UserPortraitRisk | null;
  concerns: string | null;
  model: string | null;
  generated_by: string | null;
  generated_at: string;
}

export interface UserPortraitMonth {
  period_start: string;
  period_end: string;
  stats: UserPortraitMonthStats;
  summary: UserPortraitMonthSummary | null;
  /** The period's portraits written after the summary. */
  newer_days: number;
}

/** The account's past 30 days: its numbers, and its summary if one was written. */
export async function getUserPortraitMonth(userId: string): Promise<UserPortraitMonth> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/user-portraits/users/${encodeURIComponent(userId)}/month`,
  );
  return jsonOrThrow<UserPortraitMonth>(resp);
}

/** Write the account's month summary now (the analysis model reads its daily portraits). */
export async function writeUserPortraitMonth(userId: string): Promise<UserPortraitMonth> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/user-portraits/users/${encodeURIComponent(userId)}/month`,
    { method: 'POST' },
  );
  return jsonOrThrow<UserPortraitMonth>(resp);
}

export interface UserLabels {
  labels: string[];
  /** The day of the portrait the labels come from. */
  day: string;
}

/**
 * The current labels (those of the latest portrait) of up to 200 accounts.
 * Accounts without a portrait are left out. Labels are not user tags.
 */
export async function getBulkUserLabels(
  userIds: string[],
): Promise<{ labels: Record<string, UserLabels> }> {
  const params = new URLSearchParams();
  for (const id of userIds) params.append('user_ids', id);
  const resp = await fetchWithAuth(API_BASE, `/admin/user-portraits/labels?${params.toString()}`);
  return jsonOrThrow<{ labels: Record<string, UserLabels> }>(resp);
}

/** Starts a background sweep of one UTC day (today when omitted). */
export async function runUserPortraits(
  req: { day?: string; force?: boolean } = {},
): Promise<{ day: string; started: boolean }> {
  const resp = await fetchWithAuth(API_BASE, '/admin/user-portraits/run', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(req),
  });
  return jsonOrThrow<{ day: string; started: boolean }>(resp);
}

// ========================================
// Broadcast Email
// ========================================

export interface BroadcastPreviewRequest {
  currency?: 'USD' | 'CNY';
  template_key?: string | null;
  template_vars?: Record<string, string>;
  subject?: string;
  body_html?: string;
  body_markdown?: string;
  body_text?: string;
  target_roles: string[];
  target_statuses: string[];
  // When set, restrict recipients to users who have spent more than this many
  // USD today (UTC). Omit/null for no spend filter.
  min_spend_today?: number | null;
  min_spend_today_usd?: number | null;
}

export interface BroadcastPreviewResponse {
  recipient_count: number;
  rendered_subject: string;
  rendered_body_html: string;
  rendered_body_text: string;
}

interface CreateBroadcastRequest extends BroadcastPreviewRequest {
  scheduled_at?: string | null;
}

export interface CreateBroadcastResponse {
  id: string;
  status: string;
  recipient_count: number;
  scheduled_at: string | null;
}

export interface BroadcastListItem {
  id: string;
  subject: string;
  status: string;
  recipient_count: number;
  scheduled_at: string | null;
  sent_at: string | null;
  created_by: string;
  created_at: string;
}

interface ListBroadcastsResponse {
  total: number;
  broadcasts: BroadcastListItem[];
}

export interface BroadcastRecipientItem {
  user_id: string;
  // Recipients are selected by email, so this is set in practice; typed like
  // every other user email so a display site cannot assume it.
  email: string | null;
  status: string;
  error: string | null;
  sent_at: string | null;
}

export interface BroadcastDetailResponse {
  broadcast: BroadcastListItem;
  recipients: BroadcastRecipientItem[];
  total_recipients: number;
}

export async function previewBroadcast(
  req: BroadcastPreviewRequest,
): Promise<BroadcastPreviewResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/broadcast-email/preview', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(req),
  });
  return jsonOrThrow<BroadcastPreviewResponse>(resp);
}

export async function sendTestBroadcastEmail(req: BroadcastPreviewRequest): Promise<void> {
  const resp = await fetchWithAuth(API_BASE, '/admin/broadcast-email/test', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(req),
  });
  await jsonOrThrow<{ message: string }>(resp);
}

export async function createBroadcast(
  req: CreateBroadcastRequest,
): Promise<CreateBroadcastResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/broadcast-email', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(req),
  });
  return jsonOrThrow<CreateBroadcastResponse>(resp);
}

export async function listBroadcasts(limit = 50, offset = 0): Promise<ListBroadcastsResponse> {
  const params = new URLSearchParams({ limit: String(limit), offset: String(offset) });
  const resp = await fetchWithAuth(API_BASE, `/admin/broadcast-email?${params}`);
  return jsonOrThrow<ListBroadcastsResponse>(resp);
}

export async function getBroadcastDetail(
  id: string,
  limit = 100,
  offset = 0,
): Promise<BroadcastDetailResponse> {
  const params = new URLSearchParams({ limit: String(limit), offset: String(offset) });
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/broadcast-email/${encodeURIComponent(id)}?${params}`,
  );
  return jsonOrThrow<BroadcastDetailResponse>(resp);
}

export async function cancelBroadcast(id: string): Promise<void> {
  const resp = await fetchWithAuth(API_BASE, `/admin/broadcast-email/${encodeURIComponent(id)}`, {
    method: 'DELETE',
  });
  await jsonOrThrow<{ message: string }>(resp);
}

// ========================================
// Request Export
// ========================================

interface ExportRequestsParams {
  startTime: string;
  endTime?: string;
  userId?: string;
  // Exact session id. The export mirrors the Requests tab's filters, so a
  // session-scoped list must download that session and not a superset of it.
  sessionId?: string;
  modelId?: string;
  // Match `modelId` exactly, as the list does for a link to one model.
  modelExact?: boolean;
  outcome?: RequestOutcome;
  requestType?: 'chat' | 'embedding';
  // Interactive or batch requests, or one batch's, as on the list.
  source?: RequestSource;
  batchId?: string;
  includeContent?: boolean;
  // A research export: only requests sent at or after their account's
  // research consent. Accounts that never consented are left out.
  researchConsent?: boolean;
}

/**
 * Start a download of the export the filters select, saved by the browser.
 *
 * The browser writes a file to its downloads folder as it arrives only when it
 * requests the file itself, and then it sends no `Authorization` header. So
 * this asks the gateway for a short-lived link that stands in for the header,
 * and hands the link to the browser. It resolves once the browser has the
 * link: from there only the browser's downloads list shows how the download
 * goes, including a link refused when it is followed (the console cannot see
 * that response). Read
 * through `fetch` instead, an export of a few gigabytes had to fit in the tab's
 * memory before anything was saved.
 */
export async function exportRequests(params: ExportRequestsParams): Promise<void> {
  const qs = new URLSearchParams({
    start_time: params.startTime,
  });
  if (params.endTime) qs.set('end_time', params.endTime);
  if (params.userId) qs.set('user_id', params.userId);
  if (params.sessionId) qs.set('session_id', params.sessionId);
  if (params.modelId) qs.set('model_id', params.modelId);
  if (params.modelId && params.modelExact) qs.set('model_exact', 'true');
  if (params.outcome && params.outcome !== 'all') qs.set('outcome', params.outcome);
  if (params.requestType) qs.set('request_type', params.requestType);
  setSourceParams(qs, { source: params.source, batchId: params.batchId });
  if (params.includeContent) qs.set('include_content', 'true');
  if (params.researchConsent) qs.set('research_consent', 'true');

  const resp = await fetchWithAuth(API_BASE, `/admin/export/requests/link?${qs.toString()}`, {
    method: 'POST',
  });
  if (!resp.ok) {
    const err = await resp.json().catch(() => ({}));
    const message = (err as { detail?: string }).detail ?? `Export failed (HTTP ${resp.status})`;
    throw new Error(message);
  }
  const { url } = (await resp.json()) as { url: string; expires_in: number };

  // The gateway answers with `Content-Disposition: attachment` and the file
  // name, so following the link saves the file and leaves this page as it is.
  const a = document.createElement('a');
  a.href = `${API_BASE}${url}`;
  a.download = '';
  a.rel = 'noopener';
  try {
    document.body.appendChild(a);
    a.click();
  } finally {
    document.body.removeChild(a);
  }
}

// ========================================
// Provider Quotas
// ========================================

export interface ProviderQuotaUsage {
  label: string;
  used: number | null;
  limit: number | null;
  unit: string;
  reset_at: string | null;
}

export interface ProviderQuotaResult {
  name: string;
  display_name: string;
  key_index: number | null;
  key_configured: boolean;
  key_masked: string | null;
  fetched_at: string | null;
  ok: boolean;
  error: string | null;
  usages: ProviderQuotaUsage[];
  disabled: boolean;
  /** Handle for toggling this single key; null for cookie-based credentials. */
  key_ref: string | null;
  key_disabled: boolean;
}

interface AdminProviderQuotasResponse {
  generated_at: string;
  providers: ProviderQuotaResult[];
}

export async function getProviderQuotas(): Promise<AdminProviderQuotasResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/provider-quotas');
  return jsonOrThrow<AdminProviderQuotasResponse>(resp);
}

export interface ProviderKeyByRefResponse {
  provider: string;
  key_ref: string;
  source: 'db' | 'env';
  status: 'active' | 'disabled';
  pools_updated: number;
}

export async function setProviderQuotaKeyDisabled(
  provider: string,
  keyRef: string,
  disabled: boolean,
): Promise<ProviderKeyByRefResponse> {
  const action = disabled ? 'disable' : 'enable';
  const resp = await fetchWithAuth(API_BASE, `/admin/provider-keys/by-ref/${action}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ provider, key_ref: keyRef }),
  });
  return jsonOrThrow<ProviderKeyByRefResponse>(resp);
}

// ========================================
// Provider Availability (disable / enable)
// ========================================

export interface RoutableProvider {
  provider: string;
  display_name: string;
  model_count: number;
  endpoint_count: number;
  disabled: boolean;
}

interface ListRoutableProvidersResponse {
  providers: RoutableProvider[];
}

interface SetProviderDisabledResponse {
  provider: string;
  disabled: boolean;
  affected_model_count: number;
}

export async function getRoutableProviders(): Promise<ListRoutableProvidersResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/providers/routable');
  return jsonOrThrow<ListRoutableProvidersResponse>(resp);
}

export async function setProviderDisabled(
  provider: string,
  disabled: boolean,
): Promise<SetProviderDisabledResponse> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/providers/${encodeURIComponent(provider)}/disabled`,
    {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ disabled }),
    },
  );
  return jsonOrThrow<SetProviderDisabledResponse>(resp);
}

// ========================================
// Upstream Concurrency (adaptive outbound limiter)
// ========================================

// One (provider label, API key) bucket of the gateway's AIMD outbound limiter.
// `key_fingerprint` is a truncated hash — the backend never holds or returns the
// credential itself. `successes_since_probe` counts HTTP 200s toward
// `probe_success_interval`, at which point `limit` rises by one and `probing`
// stays true until the next 429 or probe.
export interface UpstreamConcurrencyBucket {
  provider: string;
  key_fingerprint: string;
  limit: number;
  in_flight: number;
  waiting: number;
  successes_since_probe: number;
  probing: boolean;
}

export interface UpstreamConcurrencyConfig {
  enabled: boolean;
  initial_limit: number;
  max_limit: number;
  probe_success_interval: number;
  acquire_timeout_sec: number;
}

// `buckets` is empty until traffic creates one, which is the ordinary state of
// an idle gateway rather than a failure.
export interface UpstreamConcurrencyResponse {
  config: UpstreamConcurrencyConfig;
  buckets: UpstreamConcurrencyBucket[];
}

export async function getUpstreamConcurrency(): Promise<UpstreamConcurrencyResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/upstream-concurrency');
  return jsonOrThrow<UpstreamConcurrencyResponse>(resp);
}

// ========================================
// Provider Hourly Performance Stats
// ========================================

export interface ProviderStatsRow {
  hour_bucket: string;
  provider: string;
  model_id: string;
  request_count: number;
  error_count: number;
  stream_count: number;
  ttft_p50_ms: number | null;
  ttft_p95_ms: number | null;
  ttft_p99_ms: number | null;
  latency_p50_ms: number | null;
  latency_p95_ms: number | null;
  latency_p99_ms: number | null;
  throughput_avg_tps: number | null;
  throughput_p50_tps: number | null;
  throughput_p95_tps: number | null;
  prompt_tokens_avg: number | null;
  completion_tokens_avg: number | null;
  total_completion_tokens: number;
  total_prompt_tokens: number | null;
  total_reasoning_tokens: number | null;
}

interface ProviderModelPair {
  provider: string;
  model_id: string;
}

interface ProviderStatsResponse {
  rows: ProviderStatsRow[];
  providers: string[];
  models: string[];
  pairs: ProviderModelPair[];
  // Providers that have rows inside the selected window. The dropdown lists
  // above span the full retained table regardless of the selected range.
  window_providers: string[];
  // Provider label -> human-readable name. Sparse: labels retained only in
  // history are absent, and the raw label is shown for those.
  provider_display_names?: Record<string, string>;
}

export async function getProviderStats(params: {
  provider: string;
  model_id: string;
  from?: string;
  to?: string;
}): Promise<ProviderStatsResponse> {
  const search = new URLSearchParams({
    provider: params.provider,
    model_id: params.model_id,
    ...(params.from ? { from: params.from } : {}),
    ...(params.to ? { to: params.to } : {}),
  });
  const resp = await fetchWithAuth(API_BASE, `/admin/api/provider-stats?${search.toString()}`);
  return jsonOrThrow<ProviderStatsResponse>(resp);
}

export interface ProviderObservabilityTotals {
  request_count: number;
  error_count: number;
  rate_limited_count: number;
  timeout_count: number;
  server_error_count: number;
  cache_eligible_count: number;
  cache_hit_count: number;
  input_tokens: number;
  cache_eligible_input_tokens: number;
  cache_read_tokens: number;
  cache_write_tokens: number;
}

export interface ProviderObservabilityBucket {
  start_time: string;
  request_count: number;
  error_count: number;
  cache_eligible_count: number;
  cache_hit_count: number;
  cache_read_tokens: number;
  input_tokens: number;
  cache_eligible_input_tokens: number;
}

export interface ProviderErrorTypeRow {
  error_type: string;
  count: number;
  fraction: number;
}

export interface ProviderObservabilityResponse {
  provider: string;
  provider_display_name?: string | null;
  window: { from: string; to: string };
  bucket_minutes: number;
  totals: ProviderObservabilityTotals;
  buckets: ProviderObservabilityBucket[];
  error_types: ProviderErrorTypeRow[];
}

export async function getProviderObservability(params: {
  provider: string;
  model_id?: string;
  from?: string;
  to?: string;
}): Promise<ProviderObservabilityResponse> {
  const search = new URLSearchParams({
    provider: params.provider,
    ...(params.model_id ? { model_id: params.model_id } : {}),
    ...(params.from ? { from: params.from } : {}),
    ...(params.to ? { to: params.to } : {}),
  });
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/api/provider-observability?${search.toString()}`,
  );
  return jsonOrThrow<ProviderObservabilityResponse>(resp);
}

// ========================================
// Provider Token Usage
// ========================================

export type TokenUsageRange = '1h' | '24h' | '7d' | '30d';

export interface ProviderTokenUsageRow {
  currency?: 'USD' | 'CNY';
  provider: string;
  provider_display_name?: string | null;
  model_id: string;
  input_tokens: number;
  output_tokens: number;
  cached_tokens: number;
  reasoning_tokens: number;
  cost?: number;
  cost_usd: number;
  request_count: number;
}

export interface ProviderTokenUsageTotals {
  currency?: 'USD' | 'CNY';
  input_tokens: number;
  output_tokens: number;
  cached_tokens: number;
  reasoning_tokens: number;
  cost?: number;
  cost_usd: number;
  request_count: number;
}

export interface ProviderTokenUsageResponse {
  currency?: 'USD' | 'CNY';
  range: TokenUsageRange;
  window: { from: string; to: string };
  refreshed_at: string;
  rows: ProviderTokenUsageRow[];
  totals: ProviderTokenUsageTotals;
}

export async function getProviderTokenUsage(
  range: TokenUsageRange,
): Promise<ProviderTokenUsageResponse> {
  const search = new URLSearchParams({ range });
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/api/provider-token-usage?${search.toString()}`,
  );
  return jsonOrThrow<ProviderTokenUsageResponse>(resp);
}

// ========================================
// Signup Domain Allowlist
// ========================================

export interface SignupAllowedDomain {
  domain: string;
  is_wildcard: boolean;
  created_at: string | null;
  created_by: string | null;
  created_by_email: string | null;
}

interface ListSignupAllowedDomainsResponse {
  domains: SignupAllowedDomain[];
}

export async function listSignupAllowedDomains(): Promise<ListSignupAllowedDomainsResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/signup-domains');
  return jsonOrThrow<ListSignupAllowedDomainsResponse>(resp);
}

/**
 * Add a domain to the sign-up allowlist. The allowlist decides which sign-ups
 * need no approval, so the administrator confirms the change with their
 * password, a code or a fresh sign-on, as the gateway asks.
 */
export async function addSignupAllowedDomain(
  domain: string,
  password?: string,
): Promise<SignupAllowedDomain> {
  const resp = await fetchWithAuth(API_BASE, '/admin/signup-domains', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ domain, ...(password ? { password } : {}) }),
  });
  return jsonOrThrow<SignupAllowedDomain>(resp);
}

/** Remove a sign-up allowlist entry, confirmed as {@link addSignupAllowedDomain} is. */
export async function removeSignupAllowedDomain(
  domain: string,
  isWildcard: boolean,
  password?: string,
): Promise<void> {
  const params = new URLSearchParams({ wildcard: String(isWildcard) });
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/signup-domains/${encodeURIComponent(domain)}?${params.toString()}`,
    password
      ? {
          method: 'DELETE',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ password }),
        }
      : { method: 'DELETE' },
  );
  if (resp.ok) return; // 204 has no body
  // Delegate to the standard error path; jsonOrThrow throws on !ok.
  await jsonOrThrow<unknown>(resp);
}

// ========================================
// Runtime Settings (Feature Flags)
// ========================================

export interface RuntimeSettingItem {
  key: string;
  value: unknown;
  value_type: string;
  default_value: unknown;
  description: string;
  min?: number | null;
  max?: number | null;
  /**
   * Changing it needs the signed-in administrator's confirmation: a recent
   * authenticator code, the account's password, or a fresh single sign-on.
   * The admin token cannot give one.
   */
  security_relevant: boolean;
  /**
   * A role quota on a ledger kept in another currency than USD: `value`,
   * `default_value`, `min` and `max` stay USD figures, and these give the same
   * in `currency`, the unit the quota is edited and sent in.
   */
  currency?: LedgerCurrency;
  amount?: number | null;
  default_amount?: number | null;
  min_amount?: number | null;
  max_amount?: number | null;
}

/** The units a deployment's ledger can be kept in. */
export type LedgerCurrency = 'USD' | 'CNY';

export interface ListSettingsResponse {
  settings: RuntimeSettingItem[];
}

export async function listRuntimeSettings(): Promise<ListSettingsResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/settings');
  return jsonOrThrow<ListSettingsResponse>(resp);
}

/**
 * Change one runtime setting. A `security_relevant` one is confirmed like any
 * guarded change: by a recent code (the console asks for one when the gateway
 * wants it), by `password` when the administrator's account has no
 * authenticator, or by a fresh sign-in at its identity provider.
 */
export async function updateRuntimeSetting(
  key: string,
  value: unknown,
  password?: string,
  currency?: LedgerCurrency,
): Promise<RuntimeSettingItem> {
  const resp = await fetchWithAuth(API_BASE, `/admin/settings/${encodeURIComponent(key)}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      value,
      ...(currency ? { currency } : {}),
      ...(password ? { password } : {}),
    }),
  });
  return jsonOrThrow<RuntimeSettingItem>(resp);
}

/**
 * Change several runtime settings behind one confirmation. Every value is
 * checked first, and nothing is written when one is refused. Resolves to the
 * settings as written. `currency` is the unit the role quotas among `values`
 * are given in; without it the gateway reads them as USD.
 */
export async function updateRuntimeSettings(
  values: Record<string, unknown>,
  password?: string,
  currency?: LedgerCurrency,
): Promise<RuntimeSettingItem[]> {
  const resp = await fetchWithAuth(API_BASE, '/admin/settings', {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      values,
      ...(currency ? { currency } : {}),
      ...(password ? { password } : {}),
    }),
  });
  return (await jsonOrThrow<ListSettingsResponse>(resp)).settings;
}

// ========================================
// Slack Alert Snooze
// ========================================

export interface AlertSnoozeStatus {
  snoozed: boolean;
  snooze_until: number | null;
  seconds_remaining: number;
}

export async function getAlertSnooze(): Promise<AlertSnoozeStatus> {
  const resp = await fetchWithAuth(API_BASE, '/admin/alerts/snooze');
  return jsonOrThrow<AlertSnoozeStatus>(resp);
}

export async function snoozeAlerts(durationSeconds: number): Promise<AlertSnoozeStatus> {
  const resp = await fetchWithAuth(API_BASE, '/admin/alerts/snooze', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ duration_seconds: durationSeconds }),
  });
  return jsonOrThrow<AlertSnoozeStatus>(resp);
}

export async function clearAlertSnooze(): Promise<AlertSnoozeStatus> {
  const resp = await fetchWithAuth(API_BASE, '/admin/alerts/snooze', { method: 'DELETE' });
  return jsonOrThrow<AlertSnoozeStatus>(resp);
}

// ========================================
// Per-Type Slack Alert Mutes
// ========================================

export interface AlertTypeMute {
  alert_type: string;
  label: string;
  description: string;
  group: string;
  key_pattern: string;
  muted: boolean;
  /** Epoch seconds. `null` while `muted` means the mute lasts until lifted. */
  muted_until: number | null;
  muted_by: string | null;
  /** Epoch seconds the mute was set, when known. */
  muted_at: number | null;
  /**
   * The longest mute the type takes, in seconds; `null` for no limit, when a
   * mute may also last until lifted.
   */
  max_mute_seconds: number | null;
  /** Whether muting the type needs the administrator's confirmation. */
  mute_needs_confirmation: boolean;
}

interface ListAlertMutesResponse {
  types: AlertTypeMute[];
}

export async function listAlertMutes(): Promise<ListAlertMutesResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/alerts/mutes');
  return jsonOrThrow<ListAlertMutesResponse>(resp);
}

/** Mute one alert type for `durationSeconds`, or until unmuted when `null`. */
/**
 * Mute an alert type, for `durationSeconds` or until unmuted (`null`). An
 * administrator-activity type is muted for at most a day, and the
 * administrator confirms it with their password, or `''` when a code or a
 * fresh sign-on confirms; the gateway asks (`ADMIN_CONFIRMATION_REQUIRED`)
 * when no password is sent.
 */
export async function muteAlertType(
  alertType: string,
  durationSeconds: number | null,
  password?: string,
): Promise<AlertTypeMute> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/alerts/mutes/${encodeURIComponent(alertType)}`,
    {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      // An empty password says a code or a fresh single sign-on confirms.
      body: JSON.stringify({ duration_seconds: durationSeconds, ...withPassword(password) }),
    },
  );
  return jsonOrThrow<AlertTypeMute>(resp);
}

export async function unmuteAlertType(alertType: string): Promise<AlertTypeMute> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/alerts/mutes/${encodeURIComponent(alertType)}`,
    { method: 'DELETE' },
  );
  return jsonOrThrow<AlertTypeMute>(resp);
}

// ========================================
// User tags
// ========================================

/** How an account came to carry a tag: by hand, by the automatic rule, or dismissed from it. */
export type UserTagSource = 'manual' | 'auto' | 'dismissed';

export interface UserTagMembership {
  tag: string;
  source: UserTagSource;
  assigned_at: string;
  /** The administrator's user id; `null` for the automatic rule. */
  assigned_by: string | null;
  system?: boolean;
}

export interface UserTagLimits {
  quota_daily_cost: number | string | null;
  quota_monthly_cost: number | string | null;
  max_concurrent_requests: number | null;
  allowed_models: string[] | null;
  currency: string;
}

/**
 * A user tag: a group of accounts and the limits it holds them to. Each limit
 * is a ceiling over the account's own (the strictest applies); `null` sets none.
 */
export interface UserTag {
  name: string;
  description: string;
  /** Shipped with the gateway (`unattended`): cannot be deleted. */
  system: boolean;
  quota_daily_cost: number | string | null;
  quota_monthly_cost: number | string | null;
  currency: 'USD' | 'CNY';
  max_concurrent_requests: number | null;
  /** The only models members may use; `null` allows every model. */
  allowed_models: string[] | null;
  /** Given automatically to accounts with requests in `auto_min_active_hours` of the last `auto_window_hours` hours. */
  auto_enabled: boolean;
  auto_window_hours: number;
  auto_min_active_hours: number;
  /** An amount was saved in a currency the ledger has no rate for: enforced as 0 until re-entered. */
  amounts_need_review?: boolean;
  manual_members: number;
  auto_members: number;
  dismissed_members: number;
  created_at: string;
  updated_at: string;
}

/** What a create or update sets. On an update only what is sent changes; `null` clears a limit. */
export interface UserTagWrite {
  description?: string;
  quota_daily_cost?: number | null;
  quota_monthly_cost?: number | null;
  /** The currency the amounts were read in; required with an amount. */
  currency?: 'USD' | 'CNY';
  max_concurrent_requests?: number | null;
  allowed_models?: string[] | null;
  auto_enabled?: boolean;
  auto_window_hours?: number;
  auto_min_active_hours?: number;
}

export interface UserTagMember {
  user_id: string;
  email: string | null;
  login_name: string | null;
  phone: string | null;
  user_name: string | null;
  status: string | null;
  source: UserTagSource;
  assigned_at: string;
  assigned_by: string | null;
}

export interface UserTagMatch {
  user_id: string;
  email: string | null;
  login_name: string | null;
  phone: string | null;
  user_name: string | null;
  status: string | null;
  active_hours: number;
  member_source: UserTagSource | null;
}

export interface UserTagPreview {
  window_hours: number;
  min_active_hours: number;
  matched: UserTagMatch[];
  truncated: boolean;
}

const tagPath = (name: string) => `/admin/user-tags/${encodeURIComponent(name)}`;

export async function listUserTags(): Promise<{ tags: UserTag[]; currency: 'USD' | 'CNY' }> {
  const resp = await fetchWithAuth(API_BASE, '/admin/user-tags');
  return readJson(resp);
}

export async function createUserTag(data: UserTagWrite & { name: string }): Promise<UserTag> {
  const resp = await fetchWithAuth(API_BASE, '/admin/user-tags', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  });
  return readJson(resp);
}

export async function updateUserTag(name: string, data: UserTagWrite): Promise<UserTag> {
  const resp = await fetchWithAuth(API_BASE, tagPath(name), {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  });
  return readJson(resp);
}

export async function deleteUserTag(name: string): Promise<void> {
  const resp = await fetchWithAuth(API_BASE, tagPath(name), { method: 'DELETE' });
  if (!resp.ok) await readJson(resp);
}

export async function listUserTagMembers(
  name: string,
  opts: { sources?: UserTagSource[]; limit?: number; offset?: number } = {},
): Promise<{ total: number; members: UserTagMember[] }> {
  const params = new URLSearchParams();
  for (const source of opts.sources ?? []) params.append('source', source);
  params.set('limit', String(opts.limit ?? 100));
  params.set('offset', String(opts.offset ?? 0));
  const resp = await fetchWithAuth(API_BASE, `${tagPath(name)}/members?${params.toString()}`);
  return readJson(resp);
}

export async function addUserTagMembers(
  name: string,
  userIds: string[],
): Promise<{ added: string[]; unchanged: string[]; unknown: string[] }> {
  const resp = await fetchWithAuth(API_BASE, `${tagPath(name)}/members`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ user_ids: userIds }),
  });
  return readJson(resp);
}

export async function removeUserTagMember(
  name: string,
  userId: string,
): Promise<{ user_id: string; previous_source: UserTagSource; dismissed: boolean }> {
  const resp = await fetchWithAuth(
    API_BASE,
    `${tagPath(name)}/members/${encodeURIComponent(userId)}`,
    { method: 'DELETE' },
  );
  return readJson(resp);
}

export async function previewUserTagRule(
  name: string,
  bounds: { windowHours?: number; minActiveHours?: number } = {},
): Promise<UserTagPreview> {
  const params = new URLSearchParams();
  if (bounds.windowHours !== undefined) params.set('window_hours', String(bounds.windowHours));
  if (bounds.minActiveHours !== undefined) {
    params.set('min_active_hours', String(bounds.minActiveHours));
  }
  const qs = params.toString();
  const resp = await fetchWithAuth(API_BASE, `${tagPath(name)}/preview${qs ? `?${qs}` : ''}`);
  return readJson(resp);
}

export async function runUserTagRule(name: string): Promise<{ added: string[] }> {
  const resp = await fetchWithAuth(API_BASE, `${tagPath(name)}/detect`, { method: 'POST' });
  return readJson(resp);
}

// ========================================
// Per-Role Daily Quota
// ========================================

export type Role = 'free' | 'pro' | 'internal' | 'admin';

export interface AdminModelVisibilityItem {
  model_id: string;
  baseline_required_role: Role;
  override_required_role: Role | null;
  effective_required_role: Role;
  /**
   * The applications the model is reserved for: only their requests (a key the
   * application created, with its secret) reach it.
   */
  reserved_for: string[];
}

/** An application a model can be reserved for, named by its callback's host. */
export interface ReservationApplication {
  application: string;
  /** Without a secret it reaches no reserved model. */
  secret_configured: boolean;
  /** Taken off API key authorization's list: it can be removed from a reservation, not added. */
  listed: boolean;
}

export interface ListAdminModelVisibilityResponse {
  models: AdminModelVisibilityItem[];
  /** Every application a reservation names or may name. */
  applications: ReservationApplication[];
}

export interface RoleQuotaPreview {
  currency?: 'USD' | 'CNY';
  role: Role;
  quota: number;
  amount?: number;
  keys_affected: number;
  users_affected: number;
}

export interface RoleQuotaApplyResult {
  currency?: 'USD' | 'CNY';
  role: Role;
  quota: number;
  amount?: number;
  keys_updated: number;
}

export async function previewRoleQuotaApply(role: Role): Promise<RoleQuotaPreview> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/quota/role-apply-preview?role=${encodeURIComponent(role)}`,
  );
  return jsonOrThrow<RoleQuotaPreview>(resp);
}

export async function applyRoleQuota(
  role: Role,
  currency?: 'USD' | 'CNY',
): Promise<RoleQuotaApplyResult> {
  const resp = await fetchWithAuth(API_BASE, '/admin/quota/role-apply', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ role, ...(currency ? { currency } : {}) }),
  });
  return jsonOrThrow<RoleQuotaApplyResult>(resp);
}

export async function listModelVisibility(): Promise<ListAdminModelVisibilityResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/models/visibility');
  return jsonOrThrow<ListAdminModelVisibilityResponse>(resp);
}

/**
 * Change the role a model needs. A security setting: the administrator
 * confirms it with their password, a code or a fresh sign-on, as the gateway asks.
 */
export async function updateModelVisibility(
  modelId: string,
  requiredRole: Role | null,
  password?: string,
): Promise<AdminModelVisibilityItem> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/models/${encodeURIComponent(modelId)}/visibility`,
    {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ required_role: requiredRole, ...(password ? { password } : {}) }),
    },
  );
  return jsonOrThrow<AdminModelVisibilityItem>(resp);
}

/**
 * Reserve a model for exactly these applications; an empty list removes the
 * reservation. A security setting: the administrator confirms it with their
 * password, a code or a fresh sign-on, as the gateway asks.
 */
export async function updateModelReservation(
  modelId: string,
  applications: string[],
  password?: string,
): Promise<AdminModelVisibilityItem> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/models/${encodeURIComponent(modelId)}/reservation`,
    {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ applications, ...(password ? { password } : {}) }),
    },
  );
  return jsonOrThrow<AdminModelVisibilityItem>(resp);
}

export interface AdminModelConcurrencyItem {
  model_id: string;
  exempt: boolean;
}

interface ListAdminModelConcurrencyResponse {
  models: AdminModelConcurrencyItem[];
}

export async function listModelConcurrency(): Promise<ListAdminModelConcurrencyResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/models/concurrency');
  return jsonOrThrow<ListAdminModelConcurrencyResponse>(resp);
}

export async function updateModelConcurrency(
  modelId: string,
  exempt: boolean,
): Promise<AdminModelConcurrencyItem> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/models/${encodeURIComponent(modelId)}/concurrency`,
    {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ exempt }),
    },
  );
  return jsonOrThrow<AdminModelConcurrencyItem>(resp);
}

/** Highest per-model batch concurrency cap the backend accepts. */
export const MAX_BATCH_MODEL_CONCURRENCY = 10000;

export interface AdminBatchModelLimit {
  model_id: string;
  /** The model's own cap; `null` when it takes the default. */
  max_concurrency: number | null;
  /** The cap in force across every gateway process; 0 pauses batch work on the model. */
  effective_concurrency: number;
  /** Batch requests of the model running now. */
  running: number;
  /** Batch requests of the model waiting to run. */
  queued: number;
}

interface ListAdminBatchModelLimitsResponse {
  /** `BATCH_MODEL_CONCURRENCY`: the cap of a model without its own. */
  default_concurrency: number;
  models: AdminBatchModelLimit[];
}

export async function listBatchModelLimits(): Promise<ListAdminBatchModelLimitsResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/batch/models');
  return jsonOrThrow<ListAdminBatchModelLimitsResponse>(resp);
}

/** Set a model's batch concurrency cap, or clear it with `null` so the default applies. */
export async function updateBatchModelLimit(
  modelId: string,
  maxConcurrency: number | null,
): Promise<AdminBatchModelLimit> {
  const resp = await fetchWithAuth(API_BASE, `/admin/batch/models/${encodeURIComponent(modelId)}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ max_concurrency: maxConcurrency }),
  });
  return jsonOrThrow<AdminBatchModelLimit>(resp);
}

export interface RouteWeight {
  model_id: string;
  strategy: string;
  endpoint_id: string;
  provider: string;
  base_url: string | null;
  yaml_weight: number;
  override_weight: number | null;
  effective_weight: number;
}

interface ListRouteWeightsResponse {
  routes: RouteWeight[];
}

export type RoutewiseSettingValue = string | number | boolean | null;
export type RoutewiseSettingSource = 'runtime_override' | 'model_config' | 'global_default';

export interface RoutewiseSettingItem {
  key: string;
  value: RoutewiseSettingValue;
  value_type: string;
  default_value: RoutewiseSettingValue;
  source: RoutewiseSettingSource;
  overridden: boolean;
  description: string;
  min?: number | null;
  max?: number | null;
}

interface ListRoutewiseSettingsResponse {
  model_id: string;
  settings: RoutewiseSettingItem[];
}

export interface RoutewiseProbeSampleItem {
  model_id: string;
  endpoint_id: string;
  ttft_ms: number | null;
  ok: boolean;
  error: string | null;
  checked_at: string;
}

interface ListRoutewiseProbeSamplesResponse {
  samples: RoutewiseProbeSampleItem[];
}

interface ListRoutewiseProbeSamplesOptions {
  modelId?: string;
  endpointId?: string;
  sinceSeconds?: number;
  limit?: number;
}

interface RunRoutewiseProbeRequest {
  model_id?: string | null;
  endpoint_id?: string | null;
  idle_only?: boolean;
}

export interface RoutewiseProbeRunResult {
  model_id: string;
  endpoint_id: string;
  ok: boolean;
  ttft_ms: number | null;
  error: string | null;
}

export interface RunRoutewiseProbeResponse {
  results: RoutewiseProbeRunResult[];
}

export async function listRouteWeights(): Promise<RouteWeight[]> {
  const resp = await fetchWithAuth(API_BASE, '/admin/routing/weights');
  const data = await jsonOrThrow<ListRouteWeightsResponse>(resp);
  return data.routes;
}

export async function setRouteWeight(
  modelId: string,
  endpointId: string,
  weight: number,
): Promise<RouteWeight> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/routing/weights/${encodeURIComponent(modelId)}/${encodeURIComponent(endpointId)}`,
    {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ weight }),
    },
  );
  return jsonOrThrow<RouteWeight>(resp);
}

export async function clearRouteWeight(modelId: string, endpointId: string): Promise<RouteWeight> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/routing/weights/${encodeURIComponent(modelId)}/${encodeURIComponent(endpointId)}`,
    { method: 'DELETE' },
  );
  return jsonOrThrow<RouteWeight>(resp);
}

/** One model's queue-offload route: a reserved route for requests left waiting too long. */
export interface OffloadRoute {
  model_id: string;
  route_id: string;
  wait_seconds: number;
  /**
   * How many streaming requests a local engine of the model may have been sent
   * without a first token before the gateway holds the rest in line; null sends
   * every request straight to the engine.
   */
  engine_queue_limit: number | null;
  /**
   * The largest estimated prompt, in tokens, the offload route may be sent; a
   * longer request is served only by the model's other routes. Null is no limit.
   */
  max_input_tokens: number | null;
  endpoint_id: string | null;
  active: boolean;
  inactive_reason: string | null;
  updated_at: string | null;
  updated_by: string | null;
}

interface ListOffloadRoutesResponse {
  /**
   * False while UPSTREAM_CONCURRENCY_ENABLED is off: nothing queues for a remote
   * route. A local engine under an engine queue limit still holds its requests.
   */
  queue_enabled: boolean;
  /** The outbound queue's acquire timeout: the longest a request waits in that queue. */
  max_wait_seconds: number;
  offload_routes: OffloadRoute[];
}

interface ModelOffloadRouteResponse {
  model_id: string;
  offload: OffloadRoute | null;
}

export async function listOffloadRoutes(): Promise<ListOffloadRoutesResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/routing/offload-routes');
  return jsonOrThrow<ListOffloadRoutesResponse>(resp);
}

/** The optional limits of an offload policy. A null or absent one is off. */
interface OffloadRouteLimits {
  engineQueueLimit?: number | null;
  maxInputTokens?: number | null;
}

/**
 * Replace one model's offload policy. The policy is replaced whole, so a limit
 * left out of `limits` is turned off.
 */
export async function setOffloadRoute(
  modelId: string,
  routeId: string,
  waitSeconds: number,
  limits: OffloadRouteLimits = {},
): Promise<ModelOffloadRouteResponse> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/routing/offload-routes/${encodeURIComponent(modelId)}`,
    {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        route_id: routeId,
        wait_seconds: waitSeconds,
        engine_queue_limit: limits.engineQueueLimit ?? null,
        max_input_tokens: limits.maxInputTokens ?? null,
      }),
    },
  );
  return jsonOrThrow<ModelOffloadRouteResponse>(resp);
}

export async function clearOffloadRoute(modelId: string): Promise<ModelOffloadRouteResponse> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/routing/offload-routes/${encodeURIComponent(modelId)}`,
    { method: 'DELETE' },
  );
  return jsonOrThrow<ModelOffloadRouteResponse>(resp);
}

// ========================================
// Experiments — run a sampled share of a model's requests a second time, in
// shadow, with one part of the gateway changed, and compare the two outcomes
// ========================================

const EXPERIMENTS_PATH = '/admin/experiments';

/**
 * Where an engine or a prompt variant sends the shadow. `route`: the route
 * `route_id` of `model`, whatever its weight; without a `route_id` (for an
 * engine variant, only for a model other than the source) each shadow takes a
 * weighted pick among the model's routes with a weight above 0. `router`:
 * `model`'s own router picks, as for its own traffic; `model` must then be
 * another model, one only administrators may use, none of whose routes shares
 * an endpoint id with a route users reach.
 */
export interface ExperimentTarget {
  mode: 'route' | 'router';
  model: string;
  route_id: string | null;
}

/**
 * The longest text a prompt variant adds to one part of the prompt, in
 * characters as the gateway counts them ({@link promptEditChars}).
 */
export const MAX_PROMPT_EDIT_CHARS = 2000;

/**
 * How many characters the gateway counts in `text`: code points, as Python's
 * `len` does, so an emoji is one character, not the two UTF-16 units of
 * `text.length`.
 */
export function promptEditChars(text: string): number {
  return Array.from(text).length;
}

/**
 * Text a prompt variant adds to one part of the shadow's prompt, at the
 * `start` or the `end` of what that part already says: 1 to
 * {@link MAX_PROMPT_EDIT_CHARS} characters, not only whitespace, kept as
 * written.
 */
export interface ExperimentPromptEdit {
  at: 'start' | 'end';
  text: string;
}

/**
 * What an experiment's shadow changes: a kind, and that kind's fields.
 * `engine` sends the shadow to `target`; everything before the upstream call
 * runs as it did for the user's request. `prompt` also adds text to the
 * shadow's prompt: `system` to its system prompt, `user` to its last user
 * message, at least one of them; the user's request runs as they sent it. An
 * `engine` variant sets neither (the gateway answers both as `null`).
 */
export interface ExperimentVariant {
  kind: 'engine' | 'prompt';
  target: ExperimentTarget;
  system?: ExperimentPromptEdit | null;
  user?: ExperimentPromptEdit | null;
}

export type ExperimentSampleBy = 'conversation' | 'caller' | 'request';
export type ExperimentStreamFilter = 'any' | 'stream' | 'non_stream';
export type ExperimentSourceFilter = 'interactive' | 'batch' | 'any';

/** The APIs an experiment may copy requests from, in the order the console lists them. */
export const EXPERIMENT_SURFACES = ['chat', 'completions', 'messages', 'responses'] as const;
export type ExperimentSurface = (typeof EXPERIMENT_SURFACES)[number];

/**
 * The APIs whose requests a target of this mode can take. The Messages API
 * sends each request to one route, without a router, so a router target
 * takes requests from every API but Messages.
 */
export function surfacesServedBy(mode: ExperimentTarget['mode']): ExperimentSurface[] {
  return EXPERIMENT_SURFACES.filter((surface) => mode !== 'router' || surface !== 'messages');
}

/**
 * Which sampled requests an experiment may run in shadow. An empty
 * `include_roles` takes every role; `surfaces` names the APIs whose requests
 * may be copied.
 */
export interface ExperimentFilters {
  include_roles: Role[];
  exclude_roles: Role[];
  exclude_users: string[];
  exclude_projects: string[];
  exclude_organizations: string[];
  research_consent_only: boolean;
  stream: ExperimentStreamFilter;
  source: ExperimentSourceFilter;
  max_prompt_chars: number | null;
  surfaces: ExperimentSurface[];
}

/**
 * How much an experiment may run in shadow; `null` is no cap. `max_in_flight`
 * counts the shadows one gateway process runs at once; the daily caps count
 * the shadows of the current UTC day across processes.
 */
export interface ExperimentCaps {
  max_in_flight: number;
  daily_budget_usd: number | null;
  daily_requests: number | null;
  timeout_s: number;
}

/** An experiment's shadows since the start of the current UTC day. */
export interface ExperimentSpend {
  cost_usd: number;
  copied: number;
}

/**
 * Why an experiment runs nothing in shadow now: `stopped`, `expired`,
 * `experiments_disabled` (the kill switch is off), `variant_unavailable`
 * (`variant_problem` says why) or `snapshot_stale` (the process has not read
 * the experiments for a minute).
 */
export type ExperimentInactiveReason =
  | 'stopped'
  | 'expired'
  | 'experiments_disabled'
  | 'variant_unavailable'
  | 'snapshot_stale';

/** One experiment as stored, and what the gateway does with it now. */
export interface Experiment {
  experiment_id: string;
  name: string;
  notes: string;
  source_model: string;
  variant: ExperimentVariant;
  rate: number;
  sample_by: ExperimentSampleBy;
  salt: string;
  filters: ExperimentFilters;
  caps: ExperimentCaps;
  priority: 'lowest' | 'faithful';
  store_text: boolean;
  state: 'running' | 'stopped';
  expires_at: string;
  allow_shared_capacity: boolean;
  version: number;
  created_at: string | null;
  created_by: string | null;
  updated_at: string | null;
  updated_by: string | null;
  /** Whether the process that answered runs the experiment's samples in shadow now. */
  active: boolean;
  inactive_reason: ExperimentInactiveReason | string | null;
  variant_problem: string | null;
  /**
   * What to know before running it: `new_upstream`, `staging_target`,
   * `text_not_stored`, `circuit_open` and `unpriced_target`.
   */
  warnings: string[];
  /** The endpoint ids a shadow may be sent to now. */
  shadow_endpoints: string[];
  /** The per-process in-flight cap the experiment runs with (2 at most with shared capacity). */
  effective_max_in_flight: number;
  /** Whether the process that answered runs the stored version. */
  applied_here: boolean;
  /**
   * The writes of the experiment's shadows that the answering process's
   * isolation guards stopped since it started, by kind (`api_log`, `spend`,
   * `shared_spend`, `response_save`, `rejection`). Each is a wiring fault to
   * report; none should ever happen.
   */
  isolation_breaches: Record<string, number>;
  /** Null when the spend could not be read. */
  spend_today: ExperimentSpend | null;
}

/** A stored experiment this release cannot read. It never runs; delete it. */
export interface UnreadableExperiment {
  experiment_id: string;
  reason: string;
  updated_at: string | null;
  updated_by: string | null;
}

/** The global experiment settings: the kill switch and two limits. */
export interface ExperimentSettings {
  enabled: boolean;
  /** Shadows one gateway process runs at once, over every experiment. */
  max_in_flight: number;
  /** How many days results are kept. */
  retention_days: number;
}

/** What an experiment may be set to, for the form. */
export interface ExperimentLimits {
  max_experiments: number;
  max_running_per_source: number;
  default_expiry_days: number;
  max_expiry_days: number;
  max_in_flight: number;
  shared_capacity_max_in_flight: number;
  max_timeout_s: number;
  /** Whether the deployment keeps full content, without which no text is stored. */
  text_storage_available: boolean;
}

export interface ListExperimentsResponse {
  settings: ExperimentSettings;
  /** False when the process that answered has not read the experiments for a minute. */
  snapshot_fresh: boolean;
  experiments: Experiment[];
  unreadable: UnreadableExperiment[];
  limits: ExperimentLimits;
}

/**
 * Create or replace one experiment. `expected_version` is the version the edit
 * started from, or `null` to create an experiment that does not exist yet. A
 * `null` `salt` or `expires_at` keeps the stored one (a new experiment gets a
 * fresh salt and runs for the default expiry).
 */
export interface SaveExperimentPayload {
  expected_version: number | null;
  name: string;
  notes: string;
  source_model: string;
  variant: ExperimentVariant;
  rate: number;
  sample_by: ExperimentSampleBy;
  salt: string | null;
  filters: ExperimentFilters;
  caps: ExperimentCaps;
  priority: 'lowest' | 'faithful';
  store_text: boolean;
  state: 'running' | 'stopped';
  expires_at: string | null;
  allow_shared_capacity: boolean;
}

export interface DeleteExperimentResponse {
  experiment_id: string;
  deleted: boolean;
  /** False when the experiment had more results than one request deletes; the retention job removes the rest. */
  results_deleted: boolean;
}

/** One arm's distribution of a measurement. */
export interface ExperimentArmStats {
  n: number;
  mean: number | null;
  p50: number | null;
  p90: number | null;
  p99: number | null;
}

/** The paired difference, shadow minus the user's request, over the samples both served. */
export interface ExperimentDeltaStats {
  n: number;
  mean: number | null;
  median: number | null;
  ci95_low: number | null;
  ci95_high: number | null;
}

export interface ExperimentMetric {
  primary: ExperimentArmStats;
  shadow: ExperimentArmStats;
  delta: ExperimentDeltaStats;
}

export interface ExperimentBreakdownRow {
  key: string | null;
  samples: number;
  both_ok: number;
  primary_failed: number;
  shadow_failed: number;
  declined: number;
  latency_delta_ms: number | null;
  ttft_delta_ms: number | null;
}

export interface ExperimentBucket {
  start: string;
  samples: number;
  declined: number;
  shadow_ok: number;
  shadow_failed: number;
  primary_failed: number;
  both_ok: number;
  primary_latency_p50: number | null;
  shadow_latency_p50: number | null;
  primary_ttft_p50: number | null;
  shadow_ttft_p50: number | null;
}

/** How many samples one version of an experiment took, and when. */
export interface ExperimentVersionCount {
  version: number;
  samples: number;
  first_at: string;
  last_at: string;
}

/** The windows a summary covers, in hours. */
export const EXPERIMENT_SUMMARY_HOURS = [1, 6, 24, 168, 720] as const;
export type ExperimentSummaryHours = (typeof EXPERIMENT_SUMMARY_HOURS)[number];

/**
 * The comparison of one experiment's two arms over a window. The window starts
 * `hours` ago, or when the experiment was created if that is later.
 * `generated_at` says how old a cached summary is. `version` is the version
 * the summary was narrowed to, or null for every version; `versions` lists the
 * versions that took samples in the window.
 */
export interface ExperimentSummary {
  experiment_id: string;
  version: number | null;
  versions: ExperimentVersionCount[];
  hours: number;
  since: string;
  until: string;
  bucket_seconds: number;
  generated_at: string;
  counts: {
    sampled: number;
    declined: number;
    copied: number;
    primary_missing: number;
    shadow_missing: number;
  };
  outcomes: {
    both_ok: number;
    primary_ok_shadow_failed: number;
    primary_failed_shadow_ok: number;
    both_failed: number;
    aborted: number;
  };
  success: {
    n: number;
    primary_rate: number | null;
    shadow_rate: number | null;
    delta: number | null;
    ci95_low: number | null;
    ci95_high: number | null;
  };
  /** By measurement: `latency_ms`, `ttft_ms`, `completion_tokens`, `response_chars`, `cost_usd`. */
  metrics: Record<string, ExperimentMetric>;
  answers: { compared: number; identical: number; finish_reasons_differ: number };
  cost: { shadow_usd: number; primary_usd: number };
  declines: Array<{ reason: string | null; count: number }>;
  shadow_statuses: Array<{ status: string | null; error_class: string | null; count: number }>;
  /** By dimension: `surface`, `stream`, `primary_endpoint`, `shadow_endpoint`. */
  breakdowns: Record<string, ExperimentBreakdownRow[]>;
  buckets: ExperimentBucket[];
}

/** What a page of samples can be narrowed to. */
export type ExperimentOutcomeFilter =
  | 'all'
  | 'both_ok'
  | 'shadow_failed'
  | 'primary_failed'
  | 'both_failed'
  | 'declined'
  | 'aborted'
  | 'incomplete'
  | 'answers_differ';

/** What the user's request did for one sample: the answer the user got. */
export interface ExperimentPrimaryArm {
  status_code: number | null;
  endpoint_id: string | null;
  served_model_id: string | null;
  latency_ms: number | null;
  ttft_ms: number | null;
  prompt_tokens: number | null;
  completion_tokens: number | null;
  reasoning_tokens: number | null;
  cache_read_tokens: number | null;
  cost_usd: number | null;
  finish_reason: string | null;
  error: string | null;
  response_chars: number | null;
}

/** What the shadow did for one sample; `status` is how it ended. */
export interface ExperimentShadowArm extends ExperimentPrimaryArm {
  status: string | null;
  error_class: string | null;
  started_after_ms: number | null;
}

/**
 * One sampled request, both arms side by side. `shadow_request_id` names the
 * sample; `primary_request_id` is the user's request id in the request log,
 * null until it is known. `target_*` describe an engine variant's target, as
 * the sample ran it.
 */
export interface ExperimentSample {
  id: number;
  created_at: string;
  experiment_version: number;
  variant_kind: string;
  shadow_request_id: string;
  primary_request_id: string | null;
  source_model: string;
  surface: string;
  stream: boolean;
  request_source: string | null;
  user_id: string | null;
  credential_owner_id: string | null;
  role: string | null;
  prompt_chars: number | null;
  decline_reason: string | null;
  target_mode: string | null;
  target_model: string | null;
  target_route_id: string | null;
  primary: ExperimentPrimaryArm;
  shadow: ExperimentShadowArm;
  /** Compares the two answers' keyed hashes; null unless both arms answered. */
  answers_identical: boolean | null;
  has_text: boolean;
  /** Returned only by {@link getExperimentPair}, where any text was kept. */
  text?: {
    prompt: string | null;
    primary_response: string | null;
    shadow_response: string | null;
  } | null;
  metadata: Record<string, unknown>;
}

export interface ExperimentSamplesResponse {
  experiment_id: string;
  samples: ExperimentSample[];
  next_cursor: string | null;
}

function experimentPath(experimentId: string, rest = ''): string {
  return `${EXPERIMENTS_PATH}/${encodeURIComponent(experimentId)}${rest}`;
}

/** The password, only when one was given: an empty one says a code or a fresh single sign-on confirms. */
function withPassword(password: string | undefined): { password?: string } {
  return password !== undefined ? { password } : {};
}

/** Every experiment, the global settings, the unreadable rows, and the form's limits. */
export async function listExperiments(): Promise<ListExperimentsResponse> {
  const resp = await fetchWithAuth(API_BASE, EXPERIMENTS_PATH);
  return jsonOrThrow<ListExperimentsResponse>(resp);
}

/**
 * Change some of the global settings. Turning experiments on, or raising a
 * limit, answers `ADMIN_CONFIRMATION_REQUIRED` until it is sent with `password`.
 */
export async function updateExperimentSettings(
  changes: Partial<ExperimentSettings>,
  password?: string,
): Promise<ExperimentSettings> {
  const resp = await fetchWithAuth(API_BASE, `${EXPERIMENTS_PATH}/settings`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ...changes, ...withPassword(password) }),
  });
  return jsonOrThrow<ExperimentSettings>(resp);
}

export async function getExperiment(experimentId: string): Promise<Experiment> {
  const resp = await fetchWithAuth(API_BASE, experimentPath(experimentId));
  return jsonOrThrow<Experiment>(resp);
}

/**
 * Create an experiment, or replace the version `payload.expected_version` names
 * (409 when it changed). A save that starts the experiment, or runs more, or
 * something else, in shadow answers `ADMIN_CONFIRMATION_REQUIRED` until it is
 * sent with `password`.
 */
export async function saveExperiment(
  experimentId: string,
  payload: SaveExperimentPayload,
  password?: string,
): Promise<Experiment> {
  const resp = await fetchWithAuth(API_BASE, experimentPath(experimentId), {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ...payload, ...withPassword(password) }),
  });
  return jsonOrThrow<Experiment>(resp);
}

/** Stop an experiment; never asks for confirmation. */
export async function stopExperiment(experimentId: string): Promise<Experiment> {
  const resp = await fetchWithAuth(API_BASE, experimentPath(experimentId, '/stop'), {
    method: 'POST',
  });
  return jsonOrThrow<Experiment>(resp);
}

/** Delete an experiment (or an unreadable row) and its results; never asks for confirmation. */
export async function deleteExperiment(experimentId: string): Promise<DeleteExperimentResponse> {
  const resp = await fetchWithAuth(API_BASE, experimentPath(experimentId), { method: 'DELETE' });
  return jsonOrThrow<DeleteExperimentResponse>(resp);
}

/**
 * Compare an experiment's two arms over the last `hours`. `version` counts only
 * the samples taken under that version; `refresh` skips the 20-second cache.
 */
export async function getExperimentSummary(
  experimentId: string,
  {
    hours = 24,
    version = null,
    refresh = false,
  }: { hours?: ExperimentSummaryHours; version?: number | null; refresh?: boolean } = {},
): Promise<ExperimentSummary> {
  const params = new URLSearchParams({ hours: String(hours) });
  if (version !== null) params.set('version', String(version));
  if (refresh) params.set('refresh', 'true');
  const resp = await fetchWithAuth(API_BASE, experimentPath(experimentId, `/summary?${params}`));
  return jsonOrThrow<ExperimentSummary>(resp);
}

/** A page of an experiment's samples, newest first, without their text. */
export async function listExperimentPairs(
  experimentId: string,
  {
    outcome = 'all',
    limit,
    cursor,
    hours,
    version = null,
  }: {
    outcome?: ExperimentOutcomeFilter;
    limit?: number;
    cursor?: string | null;
    hours?: number;
    version?: number | null;
  } = {},
): Promise<ExperimentSamplesResponse> {
  const params = new URLSearchParams({ outcome });
  if (limit !== undefined) params.set('limit', String(limit));
  if (cursor) params.set('cursor', cursor);
  if (hours !== undefined) params.set('hours', String(hours));
  if (version !== null) params.set('version', String(version));
  const resp = await fetchWithAuth(API_BASE, experimentPath(experimentId, `/pairs?${params}`));
  return jsonOrThrow<ExperimentSamplesResponse>(resp);
}

/** One sample, by its shadow's request id, with its text if any was kept. */
export async function getExperimentPair(
  experimentId: string,
  shadowRequestId: string,
): Promise<ExperimentSample> {
  const params = new URLSearchParams({ shadow_request_id: shadowRequestId });
  const resp = await fetchWithAuth(API_BASE, experimentPath(experimentId, `/pair?${params}`));
  return jsonOrThrow<ExperimentSample>(resp);
}

export async function listRoutewiseSettings(
  modelId: string,
): Promise<ListRoutewiseSettingsResponse> {
  const params = new URLSearchParams({ model_id: modelId });
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/routewise/model-settings?${params.toString()}`,
  );
  return jsonOrThrow<ListRoutewiseSettingsResponse>(resp);
}

export async function updateRoutewiseSetting(
  modelId: string,
  key: string,
  value: RoutewiseSettingValue,
): Promise<RoutewiseSettingItem> {
  const params = new URLSearchParams({ model_id: modelId });
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/routewise/model-settings/${encodeURIComponent(key)}?${params.toString()}`,
    {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ value }),
    },
  );
  return jsonOrThrow<RoutewiseSettingItem>(resp);
}

export async function resetRoutewiseSetting(
  modelId: string,
  key: string,
): Promise<RoutewiseSettingItem> {
  const params = new URLSearchParams({ model_id: modelId });
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/routewise/model-settings/${encodeURIComponent(key)}?${params.toString()}`,
    { method: 'DELETE' },
  );
  return jsonOrThrow<RoutewiseSettingItem>(resp);
}

export async function listRoutewiseProbeSamples(
  opts: ListRoutewiseProbeSamplesOptions = {},
): Promise<ListRoutewiseProbeSamplesResponse> {
  const params = new URLSearchParams();
  if (opts.modelId) params.set('model_id', opts.modelId);
  if (opts.endpointId) params.set('endpoint_id', opts.endpointId);
  if (opts.sinceSeconds !== undefined) params.set('since_seconds', String(opts.sinceSeconds));
  if (opts.limit !== undefined) params.set('limit', String(opts.limit));
  const suffix = params.toString() ? `?${params.toString()}` : '';
  const resp = await fetchWithAuth(API_BASE, `/admin/routewise/probes${suffix}`);
  return jsonOrThrow<ListRoutewiseProbeSamplesResponse>(resp);
}

export async function runRoutewiseProbe(
  payload: RunRoutewiseProbeRequest,
): Promise<RunRoutewiseProbeResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/routewise/probes/run', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  return jsonOrThrow<RunRoutewiseProbeResponse>(resp);
}

// ========================================
// RouteWise Decisions (aggregate selection distribution per model)
// ========================================

export type DecisionsRange = '24h' | '7d' | '30d';
export type RoutewiseDecisionsRange = DecisionsRange;

export interface RoutewiseSelectionShareItem {
  endpoint: string;
  provider_type: string;
  count: number;
}

// Hedge outcome counts over ALL routewise rows in one bucket. The three counts
// partition every routewise row: not_hedged + hedged_primary_won +
// hedged_backup_won == total routewise rows in the bucket.
export interface RoutewiseDecisionBucketHedge {
  not_hedged: number;
  hedged_primary_won: number;
  hedged_backup_won: number;
}

export interface RoutewiseDecisionBucket {
  bucket_start: string; // ISO8601 UTC
  counts: Record<string, number>; // endpoint -> selection count in the bucket (attributed only)
  hedge: RoutewiseDecisionBucketHedge;
}

// Window-level hedge KPIs. hedge_rate is over all requests; backup_win_rate is
// over hedged requests. median_hedge_delay_ms is null when no hedged rows carry
// a delay sample.
export interface RoutewiseHedgeSummary {
  hedged: number;
  hedge_rate: number;
  backup_won: number;
  backup_win_rate: number;
  median_hedge_delay_ms: number | null;
}

export interface RoutewiseDecisionsResponse {
  model_id: string;
  range: RoutewiseDecisionsRange;
  bucket_seconds: number;
  total_requests: number;
  unattributed_requests: number;
  lp_status_counts: Record<string, number>;
  selection_share: RoutewiseSelectionShareItem[];
  hedge_summary: RoutewiseHedgeSummary;
  buckets: RoutewiseDecisionBucket[];
}

export async function getRoutewiseDecisions(
  modelId: string,
  range: RoutewiseDecisionsRange = '24h',
): Promise<RoutewiseDecisionsResponse> {
  const params = new URLSearchParams({ model_id: modelId, range });
  const resp = await fetchWithAuth(API_BASE, `/admin/routewise/decisions?${params.toString()}`);
  return jsonOrThrow<RoutewiseDecisionsResponse>(resp);
}

// ========================================
// Provider Routes (admin-managed runtime route targets)
// ========================================

/**
 * Which key a route sends. `'none'`: no key at all, for a route of a custom
 * provider connected without one.
 */
type ProviderRouteKeySource = 'default' | 'db' | 'env' | 'missing' | 'none';
export type ProviderRouteSource = 'yaml' | 'override' | 'runtime';
export type RouteDeploymentType = 'self_hosted' | 'provider_api';

export interface ProviderRouteApiKeyRef {
  id: string | null;
  provider: string;
  label: string | null;
  key_prefix: string | null;
  source: ProviderRouteKeySource;
}

export interface ProviderRouteOption {
  provider: string;
  label: string;
  kind: string;
  key_provider: string;
  default_base_url: string;
  /**
   * Route types this deployment allows the target to be added as, in display
   * order (the gateway's PROVIDER_ROUTE_TYPES policy). Absent means unrestricted.
   */
  route_types?: ProviderRouteType[];
  /**
   * A custom provider that serves without a key now: a route that picks no
   * key of its own sends none.
   */
  serves_without_key?: boolean;
}

export interface OpenRouterProviderOption {
  provider: string;
  label: string;
}

export type OpenRouterSortPolicy = 'price' | 'throughput' | 'latency';

export interface ProviderRoute {
  currency?: 'USD' | 'CNY';
  model_id: string;
  strategy: string;
  configured_strategy?: string | null;
  remote_strategy?: 'fixed' | 'routewise' | null;
  route_id: string;
  route_type: string;
  provider: string;
  upstream_provider: string;
  openrouter_provider?: string | null;
  openrouter_sort?: OpenRouterSortPolicy | null;
  key_provider: string;
  base_url: string;
  deployment_type?: RouteDeploymentType;
  self_hosted?: boolean;
  admission?: 'nimbus' | null;
  admission_lease_socket?: string | null;
  nimbus_instance_id?: string | null;
  api_key_id: string | null;
  api_key: ProviderRouteApiKeyRef;
  provider_model_id: string | null;
  quota_limit: number | null;
  concurrency_limit: number | null;
  quota_current_limit?: number | null;
  quota_used?: number | null;
  quota_remaining?: number | null;
  quota_reset_at?: string | null;
  endpoint_id: string;
  yaml_weight: number;
  effective_weight: number;
  source: ProviderRouteSource;
  override_applied?: boolean;
  /** Disabled by an admin: kept with its weights, selected by nothing. */
  disabled?: boolean;
  /** A config route deleted from this deployment; listed so it can be restored. */
  removed?: boolean;
  /**
   * Whether batch work may use the route: the admin's choice
   * (`batch_allowed_choice`) or, without one, its locality
   * (`batch_allowed_default`: true for a server the gateway runs itself).
   */
  batch_allowed: boolean;
  batch_allowed_default: boolean;
  batch_allowed_choice: boolean | null;
  updated_at: string | null;
  updated_by: string | null;
  /** What the route serves with now. */
  capabilities?: RouteCapabilities;
  /** What it has from models.yaml or its creation; differs only while overridden. */
  capabilities_baseline?: RouteCapabilities;
  capabilities_overridden?: boolean;
  /** Whether this route's adapter sends `reasoning_effort`, so a map can apply. */
  reasoning_effort_mappable?: boolean;
  /** The public levels the live route delivers; `null` when unknown. */
  reasoning_efforts_published?: string[] | null;
  /**
   * The public levels `/v1/models` lists for the whole model now: only those
   * every one of its routes delivers; `null` while any route's are unknown.
   */
  model_reasoning_efforts_published?: string[] | null;
  reasoning_effort_source?: 'preset' | 'override' | 'configured' | 'unknown';
  reasoning_effort_preset_label?: string | null;
}

/** A route's context window, output cap, input modalities and tool support, as served. */
export interface RouteCapabilities {
  context_length: number;
  max_output_length: number;
  input_modalities: string[];
  supports_tools: boolean;
  /**
   * Public level -> the value the upstream receives as `reasoning_effort`, in
   * the order the levels are offered; `null` when the route has none.
   */
  reasoning_effort_map?: Record<string, string> | null;
}

interface ListProviderRoutesResponse {
  currency?: 'USD' | 'CNY';
  model_id?: string;
  strategy?: string;
  configured_strategy?: string | null;
  remote_strategy?: 'fixed' | 'routewise' | null;
  provider_options: ProviderRouteOption[];
  openrouter_provider_options?: OpenRouterProviderOption[];
  routes: ProviderRoute[];
}

interface ListOpenRouterProviderOptionsResponse {
  provider_model_id: string;
  providers: OpenRouterProviderOption[];
}

/**
 * A route edit's capability change, saved in the same request as its other
 * fields. Leave both out to keep the capabilities; `reset_capabilities` clears
 * the values set in the console, so the route follows its defaults again.
 */
type RouteCapabilityEdit =
  | { capabilities?: undefined; reset_capabilities?: undefined }
  | { capabilities: RuntimeModelCapabilities; reset_capabilities?: undefined }
  | { capabilities?: undefined; reset_capabilities: true };

/**
 * The signed-in administrator's confirmation of a route save that sends the
 * provider's stored keys to a host, port or scheme none of its routes uses, or
 * that creates a model accounts other than administrators may use: the
 * password, or `''` when a code or a fresh single sign-on confirms instead.
 * Sent only once the gateway asks (`ADMIN_CONFIRMATION_REQUIRED`).
 */
interface RouteSaveConfirmation {
  password?: string;
}

interface UpdateProviderRoutePayload {
  upstream_provider: string;
  openrouter_provider?: string | null;
  openrouter_sort?: OpenRouterSortPolicy | null;
  base_url: string;
  deployment_type?: RouteDeploymentType;
  api_key_id?: string | null;
  provider_model_id?: string | null;
  quota_limit?: number | null;
  concurrency_limit?: number | null;
}

/**
 * A routing policy the console can set. A model's `strategy` can also name a
 * router only its catalog entry sets (`nimbus`), which the console shows but
 * does not set.
 */
export type ProviderRouteStrategy = 'fixed' | 'routewise';
export type SwitchableRouteStrategy = ProviderRouteStrategy | 'nimbus';

export type ProviderRouteType = 'quota' | 'concurrency' | 'on_demand';

interface CreateProviderRoutePayload {
  route_type: ProviderRouteType;
  upstream_provider: string;
  openrouter_provider?: string | null;
  openrouter_sort?: OpenRouterSortPolicy | null;
  base_url: string;
  deployment_type?: RouteDeploymentType;
  api_key_id?: string | null;
  provider_model_id: string;
  quota_limit?: number | null;
  concurrency_limit?: number | null;
  weight: number;
  /** Each route declares its own; a new route never takes the first route's. */
  capabilities: RuntimeModelCapabilities;
}

/**
 * Edit of a runtime-added route, applied in place. A field left out keeps the
 * route's value; sending the target (provider, base URL, key, provider model
 * ID) replaces it whole, and the gateway checks a changed target upstream
 * before saving it.
 */
interface UpdateProviderRouteCandidatePayload {
  upstream_provider?: string;
  openrouter_provider?: string | null;
  openrouter_sort?: OpenRouterSortPolicy | null;
  base_url?: string;
  deployment_type?: RouteDeploymentType;
  api_key_id?: string | null;
  provider_model_id?: string;
  quota_limit?: number | null;
  concurrency_limit?: number | null;
}

/** What a route accepts; every field is required when it is declared or edited. */
export interface RuntimeModelCapabilities {
  context_length: number;
  max_output_length: number;
  /** `text`, plus any of `image`, `audio` and `video`. */
  input_modalities: string[];
  supports_tools: boolean;
  /**
   * Optional: `null` (or absent) keeps the route's own map from models.yaml or
   * its creation; a map replaces it. Keys are public levels, values upstream.
   */
  reasoning_effort_map?: Record<string, string> | null;
}

interface CreateProviderRouteModelPayload extends CreateProviderRoutePayload {
  currency?: 'USD' | 'CNY';
  model_id: string;
  strategy: ProviderRouteStrategy;
  required_role?: Role;
  /** Legacy USD price strings; a native-currency runtime sends `prices` with `currency`. */
  pricing?: Record<string, string>;
  prices?: Record<string, string>;
}

interface VerifyProviderRouteResponse {
  ok: boolean;
}

export async function listProviderRoutes(): Promise<ListProviderRoutesResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/routing/provider-routes');
  return jsonOrThrow<ListProviderRoutesResponse>(resp);
}

export interface RouteEffortPreset {
  label: string;
  reasoning_effort_map: Record<string, string>;
}

export type RouteEffortPreview =
  | RouteEffortPreset
  | { reasoning_efforts_published: string[] | null };

export async function previewRouteEffortPreset(
  provider: string,
  providerModelId: string,
  baseUrl: string,
  openRouterProvider: string | null,
  modelRoutePath: string | null,
): Promise<RouteEffortPreview | null> {
  const response = await fetchWithAuth(API_BASE, '/admin/routing/reasoning-effort-preset', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      provider,
      provider_model_id: providerModelId,
      base_url: baseUrl,
      openrouter_provider: openRouterProvider,
      model_route_path: modelRoutePath,
    }),
  });
  return jsonOrThrow<RouteEffortPreview | null>(response);
}

export async function listOpenRouterProviderOptions(
  providerModelId: string,
): Promise<ListOpenRouterProviderOptionsResponse> {
  const params = new URLSearchParams({ provider_model_id: providerModelId });
  const resp = await fetchWithAuth(API_BASE, `/admin/routing/openrouter-providers?${params}`);
  return jsonOrThrow<ListOpenRouterProviderOptionsResponse>(resp);
}

export async function updateProviderRouteStrategy(
  modelId: string,
  strategy: SwitchableRouteStrategy,
): Promise<ListProviderRoutesResponse> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/routing/provider-route-strategies/${encodeURIComponent(modelId)}`,
    {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ strategy }),
    },
  );
  return jsonOrThrow<ListProviderRoutesResponse>(resp);
}

export async function createProviderRouteModel(
  payload: CreateProviderRouteModelPayload & RouteSaveConfirmation,
): Promise<ProviderRoute> {
  const resp = await fetchWithAuth(API_BASE, '/admin/routing/provider-route-models', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  return jsonOrThrow<ProviderRoute>(resp);
}

export async function verifyProviderRouteModel(
  payload: CreateProviderRouteModelPayload,
): Promise<VerifyProviderRouteResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/routing/provider-route-model-verifications', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  return jsonOrThrow<VerifyProviderRouteResponse>(resp);
}

export async function updateProviderRoute(
  modelId: string,
  routeId: string,
  payload: UpdateProviderRoutePayload & RouteCapabilityEdit & RouteSaveConfirmation,
): Promise<ProviderRoute> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/routing/provider-routes/${encodeURIComponent(modelId)}/${encodeURIComponent(routeId)}`,
    {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        upstream_provider: payload.upstream_provider,
        openrouter_provider: payload.openrouter_provider ?? null,
        openrouter_sort: payload.openrouter_sort ?? null,
        base_url: payload.base_url,
        deployment_type: payload.deployment_type,
        api_key_id: payload.api_key_id ?? null,
        provider_model_id: payload.provider_model_id ?? null,
        quota_limit: payload.quota_limit ?? null,
        concurrency_limit: payload.concurrency_limit ?? null,
        ...(payload.capabilities ? { capabilities: payload.capabilities } : {}),
        ...(payload.reset_capabilities ? { reset_capabilities: true } : {}),
        ...(payload.password !== undefined ? { password: payload.password } : {}),
      }),
    },
  );
  return jsonOrThrow<ProviderRoute>(resp);
}

export async function verifyProviderRoute(
  modelId: string,
  routeId: string,
  payload: UpdateProviderRoutePayload,
): Promise<VerifyProviderRouteResponse> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/routing/provider-route-verifications/${encodeURIComponent(modelId)}/${encodeURIComponent(routeId)}`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        upstream_provider: payload.upstream_provider,
        openrouter_provider: payload.openrouter_provider ?? null,
        openrouter_sort: payload.openrouter_sort ?? null,
        base_url: payload.base_url,
        deployment_type: payload.deployment_type,
        api_key_id: payload.api_key_id ?? null,
        provider_model_id: payload.provider_model_id ?? null,
        quota_limit: payload.quota_limit ?? null,
        concurrency_limit: payload.concurrency_limit ?? null,
      }),
    },
  );
  return jsonOrThrow<VerifyProviderRouteResponse>(resp);
}

export async function createProviderRouteCandidate(
  modelId: string,
  payload: CreateProviderRoutePayload & RouteSaveConfirmation,
): Promise<ProviderRoute> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/routing/provider-route-candidates/${encodeURIComponent(modelId)}`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    },
  );
  return jsonOrThrow<ProviderRoute>(resp);
}

export async function updateProviderRouteCandidate(
  modelId: string,
  routeId: string,
  payload: UpdateProviderRouteCandidatePayload & RouteCapabilityEdit & RouteSaveConfirmation,
): Promise<ProviderRoute> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/routing/provider-route-candidates/${encodeURIComponent(modelId)}/${encodeURIComponent(routeId)}`,
    {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    },
  );
  return jsonOrThrow<ProviderRoute>(resp);
}

/** Set one route's capabilities; they hold until reset and survive restarts. */
export async function updateProviderRouteCapabilities(
  modelId: string,
  routeId: string,
  capabilities: RuntimeModelCapabilities,
): Promise<ProviderRoute> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/routing/provider-route-capabilities/${encodeURIComponent(modelId)}/${encodeURIComponent(routeId)}`,
    {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(capabilities),
    },
  );
  return jsonOrThrow<ProviderRoute>(resp);
}

/** Return one route to the capabilities it has from models.yaml or its creation. */
export async function resetProviderRouteCapabilities(
  modelId: string,
  routeId: string,
): Promise<ProviderRoute> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/routing/provider-route-capabilities/${encodeURIComponent(modelId)}/${encodeURIComponent(routeId)}`,
    { method: 'DELETE' },
  );
  return jsonOrThrow<ProviderRoute>(resp);
}

export async function verifyProviderRouteCandidate(
  modelId: string,
  payload: CreateProviderRoutePayload,
): Promise<VerifyProviderRouteResponse> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/routing/provider-route-candidate-verifications/${encodeURIComponent(modelId)}`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    },
  );
  return jsonOrThrow<VerifyProviderRouteResponse>(resp);
}

export async function deleteProviderRoute(
  modelId: string,
  routeId: string,
): Promise<ProviderRoute> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/routing/provider-routes/${encodeURIComponent(modelId)}/${encodeURIComponent(routeId)}`,
    {
      method: 'DELETE',
    },
  );
  return jsonOrThrow<ProviderRoute>(resp);
}

function providerRoutePath(prefix: string, modelId: string, routeId: string) {
  return `/admin/routing/${prefix}/${encodeURIComponent(modelId)}/${encodeURIComponent(routeId)}`;
}

/** Disable or enable a route of either source; its config and weights are kept. */
export async function updateProviderRouteState(
  modelId: string,
  routeId: string,
  payload: { disabled: boolean },
): Promise<ProviderRoute> {
  const resp = await fetchWithAuth(
    API_BASE,
    providerRoutePath('provider-route-states', modelId, routeId),
    {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    },
  );
  return jsonOrThrow<ProviderRoute>(resp);
}

/**
 * Allow or forbid batch work on a route, or let it follow its locality again
 * (`null`: the gateway's own servers take batch work, cloud routes do not).
 */
export async function updateProviderRouteBatch(
  modelId: string,
  routeId: string,
  payload: { batch_allowed: boolean | null },
): Promise<ProviderRoute> {
  const resp = await fetchWithAuth(
    API_BASE,
    providerRoutePath('provider-route-batch', modelId, routeId),
    {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    },
  );
  return jsonOrThrow<ProviderRoute>(resp);
}

/**
 * The request that deletes a route, carrying the administrator's confirmation
 * when there is one: deleting a catalog model's last route removes the model
 * from the model catalog, which the gateway asks to confirm
 * (`ADMIN_CONFIRMATION_REQUIRED`) until it is sent with `password`, or `''`
 * when a code or a fresh single sign-on confirms instead.
 */
function routeDeletion(method: 'POST' | 'DELETE', password?: string): RequestInit {
  return password === undefined
    ? { method }
    : {
        method,
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ password }),
      };
}

/**
 * Delete a catalog route from this deployment.
 *
 * While the model has another route, Restore brings this one back. Deleting
 * the model's last route removes the model from the stored catalog, once the
 * administrator confirms it with `password`.
 */
export async function removeProviderRoute(
  modelId: string,
  routeId: string,
  password?: string,
): Promise<ListProviderRoutesResponse> {
  const resp = await fetchWithAuth(
    API_BASE,
    providerRoutePath('provider-route-removals', modelId, routeId),
    routeDeletion('POST', password),
  );
  return jsonOrThrow<ListProviderRoutesResponse>(resp);
}

/** Restore a deleted config route, with the edits and weight it had. */
export async function restoreProviderRoute(
  modelId: string,
  routeId: string,
): Promise<ListProviderRoutesResponse> {
  const resp = await fetchWithAuth(
    API_BASE,
    providerRoutePath('provider-route-removals', modelId, routeId),
    { method: 'DELETE' },
  );
  return jsonOrThrow<ListProviderRoutesResponse>(resp);
}

/**
 * Delete a runtime-added route. When it is the last route of a catalog model,
 * the model leaves the model catalog with it, once the administrator confirms
 * that with `password`; a runtime model's last route needs no confirmation.
 */
export async function deleteProviderRouteCandidate(
  modelId: string,
  routeId: string,
  password?: string,
): Promise<ListProviderRoutesResponse> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/routing/provider-route-candidates/${encodeURIComponent(modelId)}/${encodeURIComponent(routeId)}`,
    routeDeletion('DELETE', password),
  );
  return jsonOrThrow<ListProviderRoutesResponse>(resp);
}

// ========================================
// Provider API Keys (admin-managed runtime credentials)
// ========================================

export type ProviderDefinitionSource = 'built_in' | 'custom';
type ProviderDefinitionAdapterKind = 'openai_compat';

export interface ProviderDefinitionItem {
  provider: string;
  display_name: string;
  adapter_kind: string;
  default_base_url: string;
  source: ProviderDefinitionSource;
  status: string;
  keys_count: number;
  models_count: number;
  /**
   * A custom provider connected without a key, never given one since: its
   * routes send no `Authorization` header. Adding a key ends it for good, and
   * the provider then needs a key like any other.
   */
  serves_without_key?: boolean;
  created_at: string | null;
  updated_at: string | null;
}

interface ListProviderDefinitionsResponse {
  providers: ProviderDefinitionItem[];
  adapter_kinds: ProviderDefinitionAdapterKind[];
}

interface ProbeProviderDefinitionPayload {
  default_base_url: string;
  /**
   * The key the server takes. Leave it out (or `null`) for a server started
   * without one, such as vLLM or SGLang without `--api-key`, or Ollama: it is
   * then asked without an `Authorization` header, and so are its routes.
   */
  api_key?: string | null;
  probe_model_id: string;
}

export interface ProbeProviderDefinitionResponse {
  ok: boolean;
  streaming: boolean;
  first_event_ttft_ms: number | null;
  first_content_ttft_ms: number | null;
  preview: string | null;
}

interface DiscoverProviderModelsPayload {
  default_base_url: string;
  /** As for a probe: only the key typed here is sent, never a stored one. */
  api_key?: string | null;
}

/** One model a server lists: the name it serves it under, its route's provider model ID. */
export interface DiscoveredProviderModel {
  id: string;
  owned_by: string | null;
  /** The context window the server reports (vLLM's `max_model_len`), when it does. */
  context_length: number | null;
}

export interface DiscoverProviderModelsResponse {
  /** The Base URL as the gateway read it: `https://` added when it had no scheme. */
  base_url: string;
  models: DiscoveredProviderModel[];
  /** The server listed more models than the gateway returns. */
  truncated: boolean;
}

interface CreateProviderDefinitionPayload extends ProbeProviderDefinitionPayload {
  provider: string;
  display_name: string;
  adapter_kind: ProviderDefinitionAdapterKind;
  api_key_label?: string | null;
  /**
   * The administrator's password, confirming the new provider: its Base URL
   * receives the requests routed to it and the key stored for it. `''` when a
   * code or a fresh sign-on confirms instead; without one the gateway asks first
   * (`ADMIN_CONFIRMATION_REQUIRED`).
   */
  password?: string;
}

export interface UpdateProviderDefinitionPayload {
  display_name?: string | null;
  default_base_url?: string | null;
  api_key?: string | null;
  probe_model_id?: string | null;
  /**
   * The administrator's password, confirming a new Base URL: the provider's
   * stored keys are sent there. Without one the gateway asks first
   * (`ADMIN_CONFIRMATION_REQUIRED`); a code or a fresh sign-on also confirms.
   */
  password?: string;
}

interface DeleteProviderDefinitionResponse {
  provider: string;
  deleted_keys: number;
  removed_routes?: number;
  removed_models?: number;
}

export async function listProviderDefinitions(): Promise<ListProviderDefinitionsResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/provider-definitions');
  return jsonOrThrow<ListProviderDefinitionsResponse>(resp);
}

export async function probeProviderDefinition(
  payload: ProbeProviderDefinitionPayload,
): Promise<ProbeProviderDefinitionResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/provider-definitions/verify', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  return jsonOrThrow<ProbeProviderDefinitionResponse>(resp);
}

/**
 * The models an OpenAI-compatible server serves (`GET <Base URL>/models`),
 * for **Connect GPU server** to offer before anything is saved. Sends only the
 * key given here, and saves and audits nothing.
 */
export async function discoverProviderModels(
  payload: DiscoverProviderModelsPayload,
): Promise<DiscoverProviderModelsResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/provider-definitions/discover', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  return jsonOrThrow<DiscoverProviderModelsResponse>(resp);
}

export async function createProviderDefinition(
  payload: CreateProviderDefinitionPayload,
): Promise<ProviderDefinitionItem> {
  const resp = await fetchWithAuth(API_BASE, '/admin/provider-definitions', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  return jsonOrThrow<ProviderDefinitionItem>(resp);
}

export async function updateProviderDefinition(
  provider: string,
  payload: UpdateProviderDefinitionPayload,
): Promise<ProviderDefinitionItem> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/provider-definitions/${encodeURIComponent(provider)}`,
    {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    },
  );
  return jsonOrThrow<ProviderDefinitionItem>(resp);
}

/**
 * Delete a provider. A built-in provider's routes leave the model catalog with
 * it, so the administrator confirms that: `password`, or `''` when a code or a
 * fresh sign-on confirms instead; without one the gateway asks first
 * (`ADMIN_CONFIRMATION_REQUIRED`). Deleting a custom provider needs none.
 */
export async function deleteProviderDefinition(
  provider: string,
  password?: string,
): Promise<DeleteProviderDefinitionResponse> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/provider-definitions/${encodeURIComponent(provider)}`,
    password === undefined
      ? { method: 'DELETE' }
      : {
          method: 'DELETE',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ password }),
        },
  );
  return jsonOrThrow<DeleteProviderDefinitionResponse>(resp);
}

export type ProviderKeySource = 'env' | 'db';

/** Lowest user role allowed to spend a provider key. 'free' = shared by all tiers. */
export type ProviderKeyMinRole = 'free' | 'pro' | 'internal' | 'admin';

export interface ProviderApiKeyItem {
  id: string | null;
  provider: string;
  key_prefix: string;
  label: string | null;
  source: ProviderKeySource;
  status: string;
  created_at: string | null;
  /** The tier currently enforced for this credential (strictest declaration wins). */
  min_role: ProviderKeyMinRole;
  /**
   * The tier this record itself declares — what editing this row changes. Lower
   * than `min_role` when another record (a row with the same key, or an env
   * reservation for it) declares something stricter.
   */
  declared_min_role?: ProviderKeyMinRole;
  /**
   * True for an env entry listed only to expose its tier reservation, because an
   * active DB row holds the same credential. Only the tier is editable: the DB row
   * is what enables, disables or deletes the key.
   */
  reservation_only?: boolean;
}

export interface ListProviderApiKeysResponse {
  provider: string | null;
  keys: ProviderApiKeyItem[];
}

interface ListProviderApiKeyProvidersResponse {
  providers: string[];
  /**
   * The listed providers that serve without a key now: custom providers
   * connected without one and never given one since.
   */
  serves_without_key?: string[];
}

interface AddProviderApiKeyResponse {
  key: ProviderApiKeyItem;
  pools_updated: number;
}

interface DeleteProviderApiKeyResponse {
  id: string;
  provider: string;
  pools_updated: number;
}

interface DisableProviderEnvKeyResponse {
  id: string;
  provider: string;
  pools_updated: number;
}

interface EnableProviderEnvKeyResponse {
  id: string;
  provider: string;
  pools_updated: number;
}

interface RemoveProviderEnvKeyResponse {
  id: string;
  provider: string;
  pools_updated: number;
  cleared_settings: string[];
}

interface SetProviderApiKeyStatusResponse {
  id: string;
  provider: string;
  status: 'active' | 'disabled';
  pools_updated: number;
}

export interface SetProviderApiKeyMinRoleResponse {
  id: string;
  provider: string;
  min_role: ProviderKeyMinRole;
  pools_updated: number;
}

interface VerifyProviderApiKeyResponse {
  ok: boolean;
}

export async function listProviderKeys(provider?: string): Promise<ListProviderApiKeysResponse> {
  const params = new URLSearchParams();
  if (provider) params.set('provider', provider);
  const qs = params.toString();
  const path = qs ? `/admin/provider-keys?${qs}` : '/admin/provider-keys';
  const resp = await fetchWithAuth(API_BASE, path);
  return jsonOrThrow<ListProviderApiKeysResponse>(resp);
}

export async function listProviderKeyProviders(): Promise<ListProviderApiKeyProvidersResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/provider-keys/providers');
  return jsonOrThrow<ListProviderApiKeyProvidersResponse>(resp);
}

export async function addProviderKey(
  provider: string,
  apiKey: string,
  label?: string,
  minRole?: ProviderKeyMinRole,
): Promise<AddProviderApiKeyResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/provider-keys', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      provider,
      api_key: apiKey,
      ...(label ? { label } : {}),
      ...(minRole ? { min_role: minRole } : {}),
    }),
  });
  return jsonOrThrow<AddProviderApiKeyResponse>(resp);
}

/** Reserve a DB-sourced key for a tier ('free' releases it back to every tier). */
/**
 * Reserve a stored key for a tier. A security setting: the administrator
 * confirms it with their password, a code or a fresh sign-on, as the gateway asks.
 */
export async function setProviderKeyMinRole(
  id: string,
  minRole: ProviderKeyMinRole,
  password?: string,
): Promise<SetProviderApiKeyMinRoleResponse> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/provider-keys/${encodeURIComponent(id)}/min-role`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ min_role: minRole, ...(password ? { password } : {}) }),
    },
  );
  return jsonOrThrow<SetProviderApiKeyMinRoleResponse>(resp);
}

/**
 * Reserve an env-sourced key for a tier. Env keys have no row id, so they are
 * addressed by provider + env key id (as with disable/enable-env). Confirmed
 * as {@link setProviderKeyMinRole} is.
 */
export async function setProviderEnvKeyMinRole(
  provider: string,
  envKeyId: string,
  minRole: ProviderKeyMinRole,
  password?: string,
): Promise<SetProviderApiKeyMinRoleResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/provider-keys/min-role-env', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      provider,
      env_key_id: envKeyId,
      min_role: minRole,
      ...(password ? { password } : {}),
    }),
  });
  return jsonOrThrow<SetProviderApiKeyMinRoleResponse>(resp);
}

export async function verifyProviderKey(
  provider: string,
  apiKey: string,
): Promise<VerifyProviderApiKeyResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/provider-keys/verify', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ provider, api_key: apiKey }),
  });
  return jsonOrThrow<VerifyProviderApiKeyResponse>(resp);
}

export async function deleteProviderKey(id: string): Promise<DeleteProviderApiKeyResponse> {
  const resp = await fetchWithAuth(API_BASE, `/admin/provider-keys/${encodeURIComponent(id)}`, {
    method: 'DELETE',
  });
  return jsonOrThrow<DeleteProviderApiKeyResponse>(resp);
}

export async function disableProviderEnvKey(
  provider: string,
  envKeyId: string,
): Promise<DisableProviderEnvKeyResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/provider-keys/disable-env', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ provider, env_key_id: envKeyId }),
  });
  return jsonOrThrow<DisableProviderEnvKeyResponse>(resp);
}

export async function enableProviderEnvKey(
  provider: string,
  envKeyId: string,
): Promise<EnableProviderEnvKeyResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/provider-keys/enable-env', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ provider, env_key_id: envKeyId }),
  });
  return jsonOrThrow<EnableProviderEnvKeyResponse>(resp);
}

export async function removeProviderEnvKey(
  provider: string,
  envKeyId: string,
): Promise<RemoveProviderEnvKeyResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/provider-keys/remove-env', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ provider, env_key_id: envKeyId }),
  });
  return jsonOrThrow<RemoveProviderEnvKeyResponse>(resp);
}

export async function setProviderKeyStatus(
  id: string,
  enabled: boolean,
): Promise<SetProviderApiKeyStatusResponse> {
  const action = enabled ? 'enable' : 'disable';
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/provider-keys/${encodeURIComponent(id)}/${action}`,
    { method: 'POST' },
  );
  return jsonOrThrow<SetProviderApiKeyStatusResponse>(resp);
}

// ========================================
// Site Updates (homepage announcements / banner)
// ========================================

export type SiteUpdatePlacement = 'feed' | 'banner';

export interface SiteUpdateItem {
  id: string;
  title: string;
  body: string;
  placement: SiteUpdatePlacement;
  published: boolean;
  link_url: string | null;
  link_label: string | null;
  created_by: string;
  created_at: string;
  updated_at: string;
}

interface ListSiteUpdatesResponse {
  total: number;
  updates: SiteUpdateItem[];
}

export interface SiteUpdateInput {
  title: string;
  body: string;
  placement: SiteUpdatePlacement;
  published: boolean;
  link_url: string | null;
  link_label: string | null;
}

export async function listSiteUpdates(): Promise<ListSiteUpdatesResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/site-updates');
  return jsonOrThrow<ListSiteUpdatesResponse>(resp);
}

export async function createSiteUpdate(input: SiteUpdateInput): Promise<SiteUpdateItem> {
  const resp = await fetchWithAuth(API_BASE, '/admin/site-updates', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(input),
  });
  return jsonOrThrow<SiteUpdateItem>(resp);
}

export async function updateSiteUpdate(
  id: string,
  patch: Partial<SiteUpdateInput>,
): Promise<SiteUpdateItem> {
  const resp = await fetchWithAuth(API_BASE, `/admin/site-updates/${encodeURIComponent(id)}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(patch),
  });
  return jsonOrThrow<SiteUpdateItem>(resp);
}

export async function deleteSiteUpdate(id: string): Promise<void> {
  const resp = await fetchWithAuth(API_BASE, `/admin/site-updates/${encodeURIComponent(id)}`, {
    method: 'DELETE',
  });
  await jsonOrThrow<{ message: string }>(resp);
}
