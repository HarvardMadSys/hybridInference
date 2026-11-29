import { useEffect, useRef } from 'react';
import { keepPreviousData, useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  getMemberModels,
  getOrganization,
  getOrganizationMember,
  getOrganizationMembersSummary,
  getOrganizationOverview,
  getOrganizationRequestVolume,
  listOrganizationAudit,
  listOrganizationMemberUsage,
  listOrganizationMembers,
  listOrganizationModelUsage,
  listOrganizationRequests,
  removeOrganizationMember,
  restoreOrganizationMember,
  revokeMemberKey,
  setDefaultMemberLimit,
  setMemberModels,
  setMemberMonthlyLimit,
  type AuditQuery,
  type MemberQuery,
  type MonthlyLimit,
  type OrganizationPeriod,
  type RequestQuery,
} from '@/lib/api/organization';
import { APIError } from '@/lib/utils/errors';
import { useMoney } from '@/lib/hooks/useMoney';
import { useOrganizationScope } from '@/lib/hooks/organizationScope';

const THIRTY_S = 30 * 1000;

/**
 * Every cached answer of the organization console. The second part of a key is
 * the organization: `null` for that of the reader's membership, or the id of
 * the organization that the platform administrator opened, so that two
 * organizations never share an answer. A write invalidates the whole prefix of
 * its organization: a limit or a removal changes the member list, the
 * member's details, the organization's totals and the audit log together.
 */
export const ORGANIZATION_QUERY_KEY = ['organization'] as const;

/** The prefix of every cached answer of one organization (`null`: the reader's own). */
export function organizationQueryKey(id: string | null): readonly unknown[] {
  return [...ORGANIZATION_QUERY_KEY, id];
}

/** The key of one read; the ledger currency is part of it, as amounts are read in it. */
function useKey(...parts: unknown[]): unknown[] {
  const { currency } = useMoney();
  const { id } = useOrganizationScope();
  return [...organizationQueryKey(id), ...parts, currency];
}

/** The key of every change of one organization, beside the reads it caches. */
function writeKey(id: string | null): unknown[] {
  return [...organizationQueryKey(id), 'write'];
}

/** A key of the organization of the reader's membership: the second part is `null`. */
function ofOwnOrganization(key: readonly unknown[] | undefined): boolean {
  return key?.[0] === ORGANIZATION_QUERY_KEY[0] && key[1] === null;
}

function refusedAsNoAdministrator(error: unknown): boolean {
  return error instanceof APIError && error.statusCode === 403;
}

/**
 * Calls *onRefused* each time a read or a change of the organization console
 * ends in a 403: the gateway says that the account is no administrator of the
 * organization (any more). Any read or change of the reader's own
 * organization, not one in particular: a role that went shows first in the
 * read of the page the administrator opens next, or in the save of a dialog
 * that was open, while the record of the organization stays cached in the
 * frame. The organizations that the platform administrator opens do not count.
 */
export function useOrganizationRefused(onRefused: () => void, enabled = true) {
  const queryClient = useQueryClient();
  const latest = useRef(onRefused);
  useEffect(() => {
    latest.current = onRefused;
  });
  useEffect(() => {
    if (!enabled) return undefined;
    const fromReads = queryClient.getQueryCache().subscribe((event) => {
      if (event.type !== 'updated' || event.action.type !== 'error') return;
      if (!ofOwnOrganization(event.query.queryKey)) return;
      if (refusedAsNoAdministrator(event.action.error)) latest.current();
    });
    const fromChanges = queryClient.getMutationCache().subscribe((event) => {
      if (event.type !== 'updated' || event.action.type !== 'error') return;
      if (!ofOwnOrganization(event.mutation.options.mutationKey)) return;
      if (refusedAsNoAdministrator(event.action.error)) latest.current();
    });
    return () => {
      fromReads();
      fromChanges();
    };
  }, [queryClient, enabled]);
}

export function useOrganization(enabled = true) {
  const { apiRoot } = useOrganizationScope();
  return useQuery({
    queryKey: useKey('record'),
    queryFn: () => getOrganization(apiRoot),
    staleTime: THIRTY_S,
    enabled,
  });
}

export function useOrganizationOverview(period: OrganizationPeriod, granularity?: 'hour' | 'day') {
  const { apiRoot } = useOrganizationScope();
  return useQuery({
    queryKey: useKey('overview', period, granularity ?? null),
    queryFn: () => getOrganizationOverview(period, granularity, apiRoot),
    staleTime: THIRTY_S,
    placeholderData: keepPreviousData,
  });
}

export function useOrganizationMembers(params: MemberQuery) {
  const { apiRoot } = useOrganizationScope();
  return useQuery({
    queryKey: useKey('members', params),
    queryFn: () => listOrganizationMembers(params, apiRoot),
    staleTime: THIRTY_S,
    // A new page, search or order keeps the rows on screen until its answer arrives.
    placeholderData: keepPreviousData,
  });
}

export function useOrganizationMembersSummary() {
  const { apiRoot } = useOrganizationScope();
  return useQuery({
    queryKey: useKey('members-summary'),
    queryFn: () => getOrganizationMembersSummary(apiRoot),
    staleTime: THIRTY_S,
  });
}

/** The models of one member; asked for when its dialog opens. */
export function useOrganizationMemberModels(userId: string | null) {
  const { apiRoot } = useOrganizationScope();
  return useQuery({
    queryKey: useKey('member-models', userId),
    queryFn: () => getMemberModels(userId as string, apiRoot),
    staleTime: THIRTY_S,
    enabled: userId !== null,
  });
}

export function useOrganizationRequestVolume() {
  const { apiRoot } = useOrganizationScope();
  return useQuery({
    queryKey: useKey('volume'),
    queryFn: () => getOrganizationRequestVolume(apiRoot),
    staleTime: THIRTY_S,
  });
}

export function useOrganizationMember(userId: string | null, period: OrganizationPeriod) {
  const { apiRoot } = useOrganizationScope();
  return useQuery({
    queryKey: useKey('member', userId, period),
    queryFn: () => getOrganizationMember(userId as string, period, apiRoot),
    staleTime: THIRTY_S,
    enabled: userId !== null,
  });
}

export function useOrganizationRequests(params: RequestQuery) {
  const { apiRoot } = useOrganizationScope();
  return useQuery({
    queryKey: useKey('requests', params),
    queryFn: () => listOrganizationRequests(params, apiRoot),
    staleTime: THIRTY_S,
    placeholderData: keepPreviousData,
  });
}

export function useOrganizationModelUsage(period: OrganizationPeriod, enabled = true) {
  const { apiRoot } = useOrganizationScope();
  return useQuery({
    queryKey: useKey('models', period),
    queryFn: () => listOrganizationModelUsage(period, apiRoot),
    staleTime: THIRTY_S,
    enabled,
    placeholderData: keepPreviousData,
  });
}

export function useOrganizationMemberUsage(
  params: { period: OrganizationPeriod; search?: string; limit?: number; offset?: number },
  enabled = true,
) {
  const { apiRoot } = useOrganizationScope();
  return useQuery({
    queryKey: useKey('member-usage', params),
    queryFn: () => listOrganizationMemberUsage(params, apiRoot),
    staleTime: THIRTY_S,
    enabled,
    placeholderData: keepPreviousData,
  });
}

export function useOrganizationAudit(params: AuditQuery) {
  const { apiRoot } = useOrganizationScope();
  return useQuery({
    queryKey: useKey('audit', params),
    queryFn: () => listOrganizationAudit(params, apiRoot),
    staleTime: THIRTY_S,
    placeholderData: keepPreviousData,
  });
}

/** The account lists of Admin → Users, which show the status of each account. */
export const ADMIN_USERS_QUERY_KEY = ['admin', 'users'] as const;

function useOrganizationWrite<V>(write: (variables: V, root: string) => Promise<unknown>) {
  const queryClient = useQueryClient();
  const { id, apiRoot, reader } = useOrganizationScope();
  return useMutation({
    mutationKey: writeKey(id),
    mutationFn: (variables: V) => write(variables, apiRoot),
    onSuccess: () =>
      Promise.all([
        queryClient.invalidateQueries({ queryKey: organizationQueryKey(id) }),
        // A member action of the platform administrator also changes the account in
        // Admin → Users, and the organization may be the reader's own as well.
        ...(reader === 'platform'
          ? [
              queryClient.invalidateQueries({ queryKey: ADMIN_USERS_QUERY_KEY }),
              queryClient.invalidateQueries({ queryKey: organizationQueryKey(null) }),
            ]
          : []),
      ]),
  });
}

export function useSetMemberMonthlyLimit() {
  return useOrganizationWrite(
    ({ userId, limit }: { userId: string; limit: MonthlyLimit }, root: string) =>
      setMemberMonthlyLimit(userId, limit, root),
  );
}

export function useSetDefaultMemberLimit() {
  return useOrganizationWrite((limit: MonthlyLimit, root: string) =>
    setDefaultMemberLimit(limit, root),
  );
}

export function useSetMemberModels() {
  return useOrganizationWrite(
    ({ userId, disabledModels }: { userId: string; disabledModels: string[] }, root: string) =>
      setMemberModels(userId, disabledModels, root),
  );
}

export function useRevokeMemberKey() {
  return useOrganizationWrite(
    ({ userId, keyId }: { userId: string; keyId: number }, root: string) =>
      revokeMemberKey(userId, keyId, root),
  );
}

export function useRemoveOrganizationMember() {
  return useOrganizationWrite((userId: string, root: string) =>
    removeOrganizationMember(userId, root),
  );
}

export function useRestoreOrganizationMember() {
  return useOrganizationWrite((userId: string, root: string) =>
    restoreOrganizationMember(userId, root),
  );
}
