'use client';

import { useQuery } from '@tanstack/react-query';
import { useSiteConfig } from '@/components/providers/SiteConfigProvider';
import { listAdminOrganizations, type AdminOrganization } from '@/lib/api/admin';

const FIVE_MIN = 5 * 60 * 1000;
const NONE: AdminOrganization[] = [];

/**
 * The organizations of the deployment, for the filter and the column of the
 * Users tab. None on a deployment that has no organization, and none when the
 * read fails: the tab then looks as it does without organizations. Not read
 * while the deployment has organizations off, whose routes answer 404.
 */
export function useOrganizations(): AdminOrganization[] {
  const { features } = useSiteConfig();
  const { data } = useQuery({
    queryKey: ['admin', 'organizations', 'names'],
    queryFn: listAdminOrganizations,
    staleTime: FIVE_MIN,
    retry: false,
    enabled: features.organizations,
  });
  return features.organizations ? (data ?? NONE) : NONE;
}
