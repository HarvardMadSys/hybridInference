// Public (unauthenticated) client for the daily usage snapshot behind /stats.

import { config } from '@/config/env';

const API_BASE = config.apiBase;

export type ClientKind = 'coding' | 'general' | 'custom' | 'chat' | 'direct';

/** One model's successful requests and tokens, in total and per day of ``daily``. */
export interface ModelTraffic {
  requests: number;
  tokens: number;
  daily_requests: number[];
  daily_tokens: number[];
}

export interface PublicStats {
  schema_version: 1;
  generated_at: string;
  window: { start: string; end: string; days: number };
  weeks: string[];
  first_week_partial: boolean;
  last_week_partial: boolean;
  totals: {
    tokens: number;
    input_tokens: number;
    output_tokens: number;
    requests: number;
    accounts: number;
    cached_input_share: number;
  };
  /**
   * The headline numbers over everything recorded since ``since``, not only the
   * window the charts cover. Absent from snapshots made before it was added.
   */
  all_time?: {
    since: string;
    tokens: number;
    input_tokens: number;
    output_tokens: number;
    requests: number;
    accounts: number;
    countries: { total: number; total_min_requests: number; continents: number };
    languages: {
      total: number;
      accounts_classified: number;
      accounts_non_english: number;
    } | null;
    agents: { clients_total: number; clients_multi_account: number; products_total: number };
  };
  /** Accounts at snapshot time; absent from snapshots made before it was added. */
  registrations?: { approved: number; waiting: number } | null;
  daily: { date: string; input_tokens: number; output_tokens: number; requests: number }[];
  /**
   * Traffic by the model each request named. Models not offered to the public,
   * including retired ones, are counted together in ``other``. Absent from
   * snapshots made before it was added, and null when the catalog was unreadable.
   */
  models?: { items: (ModelTraffic & { name: string })[]; other: ModelTraffic | null } | null;
  countries: {
    total: number;
    total_min_requests: number;
    continents: number;
    weekly: { any: number; min_requests: number }[];
    top: { code: string; alpha2: string | null; share: number }[];
    all: { code: string; alpha2: string | null; continent: string; level: number }[];
    /**
     * The first day the counts above cover: the window's first day, or a later
     * one when the country data does not reach back that far. Absent from
     * older snapshots.
     */
    since?: string;
  };
  languages: {
    total: number;
    weekly: number[];
    items: { code: string; accounts: number | null }[];
    accounts_classified: number;
    accounts_non_english: number;
    messages_sampled: number;
  } | null;
  agents: {
    clients_total: number;
    clients_multi_account: number;
    products_total: number;
    weekly: { clients: number; products: number }[];
    products: { name: string; kind: ClientKind; tokens: number; accounts: number | null }[];
    kinds: { kind: ClientKind; token_share: number }[];
    kind_weekly: Record<ClientKind, number>[];
  };
  thresholds: {
    min_client_requests: number;
    min_country_requests: number;
    min_public_accounts: number;
  };
}

export type PublicStatsResult =
  | { status: 'ok'; stats: PublicStats }
  | { status: 'unavailable' }
  | { status: 'error' };

/**
 * Fetch the newest public usage snapshot.
 *
 * Resolves to ``unavailable`` when the deployment does not publish stats (or
 * has not produced a snapshot yet) and to ``error`` on any other failure, so
 * the page can say which it is instead of throwing.
 */
export async function getPublicStats(): Promise<PublicStatsResult> {
  try {
    const resp = await fetch(`${API_BASE}/public-stats`, {
      headers: { Accept: 'application/json' },
    });
    if (resp.status === 404) return { status: 'unavailable' };
    if (!resp.ok) return { status: 'error' };
    const stats = (await resp.json()) as PublicStats;
    if (stats?.schema_version !== 1) return { status: 'error' };
    return { status: 'ok', stats };
  } catch {
    return { status: 'error' };
  }
}
