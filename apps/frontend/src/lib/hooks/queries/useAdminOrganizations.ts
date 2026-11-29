import { keepPreviousData, useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  attachConnection,
  createOrganization,
  deleteOrganization,
  detachConnection,
  listOrganizations,
  restoreOrganization,
  setOrganizationLimit,
  setOrganizationRole,
  suspendOrganization,
  type DeleteOrganization,
  type OrganizationListQuery,
} from '@/lib/api/adminOrganizations';
import type { MonthlyLimit, OrganizationRole } from '@/lib/api/organization';
import { useMoney } from '@/lib/hooks/useMoney';
import { ADMIN_USERS_QUERY_KEY, organizationQueryKey } from './useOrganization';

const THIRTY_S = 30 * 1000;

/**
 * The organizations of the Admin console: the list, and the names that the
 * filter of Admin → Users reads (`['admin', 'organizations', 'names']`).
 */
export const ADMIN_ORGANIZATIONS_QUERY_KEY = ['admin', 'organizations'] as const;

/** The list of organizations, with the usage of a period when it names one. */
export function useAdminOrganizationList(params: OrganizationListQuery) {
  const { currency } = useMoney();
  return useQuery({
    queryKey: [...ADMIN_ORGANIZATIONS_QUERY_KEY, 'list', params, currency],
    queryFn: () => listOrganizations(params),
    staleTime: THIRTY_S,
    // A new page, search, order or period keeps the rows on screen until its answer arrives.
    placeholderData: keepPreviousData,
  });
}

/**
 * A change that the platform administrator makes to one organization. It
 * changes the list, the pages of that organization and the accounts of Admin →
 * Users together, so all three are read again before the change is reported
 * done. The organization may also be the reader's own, so its own console is
 * read again too.
 */
function usePlatformWrite<V, R>(id: string | null, write: (variables: V) => Promise<R>) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: write,
    onSuccess: () =>
      Promise.all([
        queryClient.invalidateQueries({ queryKey: ADMIN_ORGANIZATIONS_QUERY_KEY }),
        queryClient.invalidateQueries({ queryKey: ADMIN_USERS_QUERY_KEY }),
        queryClient.invalidateQueries({ queryKey: organizationQueryKey(null) }),
        id === null
          ? Promise.resolve()
          : queryClient.invalidateQueries({ queryKey: organizationQueryKey(id) }),
      ]),
  });
}

export function useCreateOrganization() {
  return usePlatformWrite(
    null,
    (input: { name: string; providerIds: string[]; limit: MonthlyLimit }) =>
      createOrganization(input),
  );
}

export function useAttachConnection(id: string) {
  return usePlatformWrite(id, (providerId: string) => attachConnection(id, providerId));
}

export function useDetachConnection(id: string) {
  return usePlatformWrite(id, (providerId: string) => detachConnection(id, providerId));
}

export function useSetOrganizationRole(id: string) {
  return usePlatformWrite(
    id,
    ({ userId, role, password }: { userId: string; role: OrganizationRole; password?: string }) =>
      setOrganizationRole(id, userId, role, password),
  );
}

export function useSetOrganizationLimit(id: string) {
  return usePlatformWrite(id, (limit: MonthlyLimit) => setOrganizationLimit(id, limit));
}

export function useSuspendOrganization(id: string) {
  return usePlatformWrite(id, () => suspendOrganization(id));
}

export function useRestoreOrganization(id: string) {
  return usePlatformWrite(id, () => restoreOrganization(id));
}

/**
 * Delete the organization. Its cached pages are dropped, not read again: the
 * organization is gone, and a read would only answer 404.
 */
export function useDeleteOrganization(id: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (input: DeleteOrganization) => deleteOrganization(id, input),
    onSuccess: () => {
      queryClient.removeQueries({ queryKey: organizationQueryKey(id) });
      return Promise.all([
        queryClient.invalidateQueries({ queryKey: ADMIN_ORGANIZATIONS_QUERY_KEY }),
        queryClient.invalidateQueries({ queryKey: ADMIN_USERS_QUERY_KEY }),
        // The organization may also have been the reader's own.
        queryClient.invalidateQueries({ queryKey: organizationQueryKey(null) }),
      ]);
    },
  });
}
