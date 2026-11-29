import type { StatusTone } from '@/components/features/console-shared/StatusPill';
import type { OrganizationStatus } from '@/lib/api/organization';
import { organizationPagesRoot } from '@/lib/api/organizationRoots';

/**
 * The pill of an organization's status. A suspended organization has the
 * colors of a suspended account in Admin → Users: both can be made active
 * again.
 */
export function organizationStatusTone(status: OrganizationStatus | undefined): StatusTone {
  return status === 'suspended'
    ? {
        label: 'Suspended',
        pill: 'bg-amber-50 text-amber-700 ring-amber-600/20',
        dot: 'bg-amber-500',
      }
    : {
        label: 'Active',
        pill: 'bg-emerald-50 text-emerald-700 ring-emerald-600/20',
        dot: 'bg-emerald-500',
      };
}

/** One page of an organization, for the platform administrator: its Overview by default. */
export function organizationPagesHref(id: string, page = 'overview'): string {
  return `${organizationPagesRoot(id)}/${page}`;
}
