// Shared types for the admin Users tab.
// UserRow mirrors backend UserListItem (decimals decoded as numbers/strings
// — keep numeric strings for safety and parse where needed).

import type { OrganizationRef } from '@/lib/api/organization';
import type { Currency } from '@/lib/utils/money';

export type UserStatus = 'pending_approval' | 'active' | 'suspended' | 'rejected' | 'deleted';

export type UserRole = 'free' | 'pro' | 'internal' | 'admin';

export interface UserRow {
  currency?: 'USD' | 'CNY';
  id: string;
  /** `null` for an account that signs in with a login name instead. */
  email: string | null;
  login_name?: string | null;
  phone?: string | null;
  user_name: string | null;
  role: UserRole;
  status: UserStatus;
  email_verified: boolean;
  approval_note: string | null;
  reviewed_at: string | null;
  reviewed_by: string | null;
  signup_reason: string | null;
  admin_note: string | null;
  /** Admin-created API-key-only account; absent from an older gateway. */
  is_service_account?: boolean;
  created_at: string;
  last_login_at: string | null;
  has_key: boolean;
  key_prefix: string | null;
  key_status: string | null;
  usage_today?: string | number;
  usage_today_usd: string; // Decimal serialised
  usage_month?: string | number;
  usage_month_usd: string;
  usage_alltime?: string | number;
  usage_alltime_usd: string;
  usage_alltime_requests: number | null;
  usage_alltime_tokens: number | null;
  /** All-time input tokens; null until loaded, absent from an older gateway. */
  usage_alltime_prompt_tokens?: number | null;
  /** All-time output tokens; null until loaded, absent from an older gateway. */
  usage_alltime_completion_tokens?: number | null;
  /** The part of the input tokens read from a prompt cache, all-time. */
  usage_alltime_cache_read_tokens?: number | null;
  /** The organization the account is a member of and its role there; absent from an older gateway. */
  organization?: OrganizationRef | null;
  /** The user tags that apply to the account; absent from an older gateway. */
  tags?: string[];
}

export interface CostHistoryPoint {
  currency?: 'USD' | 'CNY';
  day: string; // YYYY-MM-DD
  cost?: string;
  cost_usd: string; // Decimal
  requests: number;
}

export interface SummaryUserItem {
  currency?: 'USD' | 'CNY';
  id: string;
  email: string | null;
  login_name?: string | null;
  phone?: string | null;
  user_name: string | null;
  role: UserRole;
  today_cost?: string;
  today_cost_usd: string;
  avg_prior_7d?: string;
  avg_prior_7d_usd: string;
  quota_daily?: number | null;
  quota_daily_usd: number | null;
  multiplier: number | null;
}

export interface SummaryCard {
  currency?: 'USD' | 'CNY';
  count: number;
  top: SummaryUserItem[];
}

export interface UsersSummary {
  currency?: 'USD' | 'CNY';
  pending: SummaryCard;
  top_spenders_today: SummaryCard;
  anomalies: SummaryCard;
  near_quota: SummaryCard;
}

export type SortBy =
  | 'created'
  | 'cost_today'
  | 'cost_month'
  | 'cost_alltime'
  | 'last_login'
  | 'requests'
  | 'tokens';

export type QuotaStateFilter = 'near' | 'over' | 'custom' | 'default';

export interface FilterState {
  status: UserStatus | null;
  /** Account tier. Null lists every tier. */
  role: UserRole | null;
  /** True lists only service accounts. Null lists every account. */
  serviceAccount?: true | null;
  search: string;
  sortBy: SortBy;
  minCostToday: number | null;
  minCostMonth: number | null;
  quotaState: QuotaStateFilter | null;
  provider: string | null;
  activeWithinHours: number | null;
  anomaly: boolean | null;
  /** The id of an organization, or `none` for the accounts that have none. */
  organization?: string | null;
  /** Only the users this user tag applies to. */
  tag: string | null;
  view: string | null; // built-in or saved-view id
}

export interface SavedView {
  id: string; // slug
  name: string;
  builtin: boolean;
  filterState: FilterState;
  /**
   * Set on a view saved under another currency than the ledger's: the currency
   * its spend thresholds were in, which are left out here. Never stored.
   */
  thresholdsLeftOut?: Currency;
}

export type Density = 'comfortable' | 'compact';
