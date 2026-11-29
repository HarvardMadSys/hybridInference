'use client';

import { createContext, useContext, useMemo, type ReactNode } from 'react';
import { OWN_ORGANIZATION_ROOT, organizationRootFor } from '@/lib/api/organizationRoots';

/**
 * Which organization the pages of the organization console show, and to whom.
 *
 * The console of an organization administrator shows the organization of the
 * account's membership: no call names it, and the gateway takes it from the
 * session. The platform administrator opens any organization by its id, and
 * the same pages read it below `/admin/organizations/{id}`. Everything that
 * depends on this comes from here: the root of the gateway's routes, the id in
 * each cached answer, the address of each page, and who reads.
 */
export interface OrganizationScope {
  /** The organization of the path, or `null` for that of the reader's membership. */
  id: string | null;
  /** The root of the gateway's routes for this organization. */
  apiRoot: string;
  /** The root of the console's pages for this organization. */
  pagesRoot: string;
  /** An administrator of the organization, or the platform administrator. */
  reader: 'organization' | 'platform';
}

/** The organization console of an organization administrator: its own organization. */
export const OWN_ORGANIZATION: OrganizationScope = {
  id: null,
  apiRoot: OWN_ORGANIZATION_ROOT,
  pagesRoot: '/dashboard/organization',
  reader: 'organization',
};

/** The pages of one organization that the platform administrator opened. */
export function platformOrganizationScope(id: string): OrganizationScope {
  return {
    id,
    apiRoot: organizationRootFor(id),
    pagesRoot: `/dashboard/admin/organizations/${encodeURIComponent(id)}`,
    reader: 'platform',
  };
}

const ScopeContext = createContext<OrganizationScope>(OWN_ORGANIZATION);

/** Shows the organization of *id* to the platform administrator, in everything below it. */
export function PlatformOrganizationScope({ id, children }: { id: string; children: ReactNode }) {
  const scope = useMemo(() => platformOrganizationScope(id), [id]);
  return <ScopeContext.Provider value={scope}>{children}</ScopeContext.Provider>;
}

/** The organization the pages show; outside a scope, that of the reader's membership. */
export function useOrganizationScope(): OrganizationScope {
  return useContext(ScopeContext);
}
