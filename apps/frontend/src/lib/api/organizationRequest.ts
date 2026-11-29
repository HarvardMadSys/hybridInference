import type { Currency } from '@/lib/utils/money';

/**
 * What the requests of the organization routes share, for the organization
 * console and for the platform administrator's organization pages.
 */

/**
 * A monthly limit to save: the amount in the ledger currency, or `null` for
 * no limit. On a ledger that is not in USD the currency travels with it, so
 * the gateway refuses a page that was loaded before the ledger changed.
 */
export interface MonthlyLimit {
  amount: number | null;
  currency: Currency;
}

/** The query string of the given parameters, without the empty ones; `''` for none. */
export function queryString(params: Record<string, string | number | undefined>): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== '') search.set(key, String(value));
  }
  const text = search.toString();
  return text ? `?${text}` : '';
}

/** The body of a monthly limit: the USD field, or the native amount with its currency. */
export function limitBody(limit: MonthlyLimit): Record<string, unknown> {
  return limit.currency === 'USD'
    ? { monthly_limit_usd: limit.amount }
    : { monthly_limit: limit.amount, currency: limit.currency };
}
