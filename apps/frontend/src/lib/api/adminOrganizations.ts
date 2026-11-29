import { fetchWithAuth } from './client';
import { apiErrorFromResponse } from './detail';
import { config } from '@/config/env';
import type {
  MonthlyLimit,
  Organization,
  OrganizationPeriod,
  OrganizationRole,
} from './organization';
import { organizationRootFor } from './organizationRoots';
import { APIError } from '@/lib/utils/errors';
import type { Currency } from '@/lib/utils/money';

/**
 * The organizations of the deployment, for the platform administrator: the
 * list with the usage of a period, and the changes that only the platform
 * administrator makes (a new organization, its SSO connections, its
 * administrators, its limit, suspend, restore and delete).
 *
 * The pages of one organization are those of the organization console, read
 * below `/admin/organizations/{id}` (`organizationRootFor`).
 */

const API_BASE = config.apiBase;

export type OrganizationListStatus = 'all' | 'active' | 'suspended';
export type OrganizationListOrder = 'name' | 'members' | 'requests' | 'spend' | 'month_spend';

/** One row of the list. The usage is that of the period, and `null` in a list without one. */
export interface OrganizationListItem extends Organization {
  /** The email domains of its SSO connections. */
  domains: string[];
  /** The logged requests of its members in the period, free and failed ones too. */
  requests: number | null;
  cost_usd: number | null;
  cost?: number | null;
  /** Its part of what all organizations spent in the period, from 0 to 1. */
  spend_share: number | null;
}

/** The figures over all organizations, whatever the list is narrowed to. */
export interface OrganizationTotals {
  organizations: number;
  members: number;
  requests: number | null;
  cost_usd: number | null;
  cost?: number | null;
  currency?: Currency;
}

/** An `SSO_PROVIDERS` entry that belongs to no organization, and can be attached to one. */
export interface AvailableConnection {
  provider_id: string;
  display_name?: string | null;
  domains: string[];
  enabled: boolean;
}

/** What a connection is called in a list to choose from: its id and its domains. */
export function connectionChoice(connection: AvailableConnection): string {
  const domains = connection.domains.length > 0 ? ` · ${connection.domains.join(', ')}` : '';
  return `${connection.provider_id}${domains}${connection.enabled ? '' : ' (turned off)'}`;
}

export interface OrganizationList {
  organizations: OrganizationListItem[];
  /** The number of organizations after `status` and `search`. */
  total: number;
  period: OrganizationPeriod | null;
  totals: OrganizationTotals;
  status_counts: { active: number; suspended: number };
  available_connections: AvailableConnection[];
}

export interface OrganizationListQuery {
  /** Without a period the rows have no usage, and the gateway reads none. */
  period?: OrganizationPeriod;
  status?: OrganizationListStatus;
  search?: string;
  /** An order by `requests` or `spend` needs a period. */
  sortBy?: OrganizationListOrder;
  order?: 'asc' | 'desc';
  limit?: number;
  offset?: number;
}

/** What a new organization, or an attached connection, made members of. */
export interface MembersAdded {
  organization: Organization;
  members_added: number;
}

/** What a delete did. */
export interface OrganizationDeleted {
  message: string;
  /** The member accounts that were active and are now suspended. */
  accounts_suspended: number;
  /** The `SSO_PROVIDERS` entries this delete switched off. */
  connections_disabled: string[];
}

export interface DeleteOrganization {
  /** The name that the typed text was compared with: the gateway compares it too. */
  confirmName: string;
  /** Switch the `SSO_PROVIDERS` entries of the organization off (the default of the gateway). */
  disableConnections: boolean;
  /** The administrator's password, for an account that confirms with it. */
  password?: string;
}

/**
 * The answer, or the gateway's refusal with its sentence. A refusal of these
 * routes also names its cause by a code (`{ error: { code } }`), which
 * `organizationRefusal` reads: several causes of a delete share one status.
 */
async function answer<T>(resp: Response): Promise<T> {
  if (resp.ok) return resp.json() as Promise<T>;
  let code: string | null = null;
  try {
    const body = (await resp.clone().json()) as Record<string, unknown> | null;
    const envelope = (body && typeof body.detail === 'object' ? body.detail : body) as Record<
      string,
      unknown
    > | null;
    const error = envelope?.error as Record<string, unknown> | undefined;
    if (error && typeof error.code === 'string') code = error.code;
  } catch {
    // No JSON body: the status alone says what failed.
  }
  const error = await apiErrorFromResponse(resp);
  if (code) error.details = { ...error.details, organization_refusal: code };
  throw error;
}

/** The code of a refusal of these routes (`confirm_name_mismatch`, `last_sign_in`, …), or null. */
export function organizationRefusal(error: unknown): string | null {
  if (!(error instanceof APIError)) return null;
  const code = error.details?.organization_refusal;
  return typeof code === 'string' ? code : null;
}

function query(params: Record<string, string | number | undefined>): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== '') search.set(key, String(value));
  }
  const text = search.toString();
  return text ? `?${text}` : '';
}

async function send<T>(method: string, path: string, body?: unknown): Promise<T> {
  const init: RequestInit =
    body === undefined
      ? { method }
      : { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) };
  return answer<T>(await fetchWithAuth(API_BASE, path, init));
}

function limitBody(limit: MonthlyLimit): Record<string, unknown> {
  return limit.currency === 'USD'
    ? { monthly_limit_usd: limit.amount }
    : { monthly_limit: limit.amount, currency: limit.currency };
}

export async function listOrganizations(params: OrganizationListQuery): Promise<OrganizationList> {
  return answer<OrganizationList>(
    await fetchWithAuth(
      API_BASE,
      `/admin/organizations${query({
        period: params.period,
        status: params.status,
        search: params.search,
        sort_by: params.sortBy,
        order: params.order,
        limit: params.limit,
        offset: params.offset,
      })}`,
    ),
  );
}

/** Make an organization from one SSO connection; the accounts that match it become members. */
export function createOrganization(input: {
  name: string;
  providerIds: string[];
  limit: MonthlyLimit;
}): Promise<MembersAdded> {
  return send<MembersAdded>('POST', '/admin/organizations', {
    name: input.name,
    provider_ids: input.providerIds,
    ...limitBody(input.limit),
  });
}

/** Set the monthly limit of the organization, or clear it with an amount of `null`. */
export function setOrganizationLimit(id: string, limit: MonthlyLimit): Promise<Organization> {
  return send<Organization>('PATCH', organizationRootFor(id), limitBody(limit));
}

export function attachConnection(id: string, providerId: string): Promise<MembersAdded> {
  return send<MembersAdded>(
    'PUT',
    `${organizationRootFor(id)}/connections/${encodeURIComponent(providerId)}`,
  );
}

export function detachConnection(id: string, providerId: string): Promise<Organization> {
  return send<Organization>(
    'DELETE',
    `${organizationRootFor(id)}/connections/${encodeURIComponent(providerId)}`,
  );
}

/**
 * Give a member the administrator role of the organization, or take it back.
 * To give it, the signed-in administrator confirms (`password`, or a code or
 * a fresh single sign-on, which the request does not carry).
 */
export async function setOrganizationRole(
  id: string,
  userId: string,
  role: OrganizationRole,
  password?: string,
): Promise<void> {
  await send<{ message: string }>(
    'PUT',
    `${organizationRootFor(id)}/members/${encodeURIComponent(userId)}/role`,
    { role, ...(password ? { password } : {}) },
  );
}

/** The gateway refuses the members of a suspended organization; nothing else changes. */
export function suspendOrganization(id: string): Promise<Organization> {
  return send<Organization>('POST', `${organizationRootFor(id)}/suspend`);
}

export function restoreOrganization(id: string): Promise<Organization> {
  return send<Organization>('POST', `${organizationRootFor(id)}/restore`);
}

/** Delete an organization. This cannot be undone: its active members are suspended. */
export function deleteOrganization(
  id: string,
  input: DeleteOrganization,
): Promise<OrganizationDeleted> {
  return send<OrganizationDeleted>('DELETE', organizationRootFor(id), {
    confirm_name: input.confirmName,
    disable_connections: input.disableConnections,
    ...(input.password ? { password: input.password } : {}),
  });
}
