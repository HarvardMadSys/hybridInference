'use client';

import type { ReactNode } from 'react';
import Link from 'next/link';
import { useParams, usePathname } from 'next/navigation';
import { AdminBackLink, AdminFrame } from '@/components/features/admin/AdminFrame';
import { AdminNotice } from '@/components/features/admin/AdminPrimitives';
import { BUTTON_SECONDARY } from '@/components/features/admin/adminStyles';
import { StatusPill } from '@/components/features/console-shared/StatusPill';
import { OrganizationTabNav } from '@/components/features/organization/OrganizationTabNav';
import {
  OrganizationPeriodProvider,
  RetryButton,
  useFailedRead,
} from '@/components/features/organization/parts';
import { useAdminTwoFactorPassed } from '@/components/features/twoFactor/AdminTwoFactorGate';
import { useOrganization } from '@/lib/hooks/queries/useOrganization';
import { PlatformOrganizationScope } from '@/lib/hooks/organizationScope';
import { APIError } from '@/lib/utils/errors';
import { organizationStatusTone } from '@/components/features/admin/organizations/organizationStatus';
import { OrganizationsFeatureGate } from '@/components/features/admin/organizations/OrganizationsFeatureGate';

const LIST = '/dashboard/admin/organizations';

/**
 * The pages of one organization, for the platform administrator: those of the
 * organization console, for the organization of the path. The header names the
 * organization and its status; a suspended organization says on each page
 * what the gateway refuses.
 */
export default function PlatformOrganizationLayout({ children }: { children: ReactNode }) {
  const params = useParams<{ id: string }>();
  const id = params?.id ?? '';
  return (
    <OrganizationsFeatureGate>
      <PlatformOrganizationScope id={id}>
        <OrganizationFrame id={id}>{children}</OrganizationFrame>
      </PlatformOrganizationScope>
    </OrganizationsFeatureGate>
  );
}

function OrganizationFrame({ id, children }: { id: string; children: ReactNode }) {
  // The header is drawn above the gate of the second factor: it reads the
  // organization only once the gate lets administration through.
  const query = useOrganization(useAdminTwoFactorPassed());
  const { data } = query;
  const read = useFailedRead(query);
  const missing = query.error instanceof APIError && query.error.statusCode === 404;
  // The Settings page reads the same organization and says itself that the read failed.
  const onSettings = (usePathname() ?? '').endsWith('/settings');

  return (
    <AdminFrame
      header={
        <header className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1">
          <AdminBackLink href={LIST}>Organizations</AdminBackLink>
          <span aria-hidden="true" className="text-[13px] text-gray-300">
            /
          </span>
          <h1 className="min-w-0 truncate text-[18px] font-semibold tracking-tight text-gray-900">
            {data?.name ?? (missing ? 'Organization not found' : id)}
          </h1>
          {data ? <StatusPill tone={organizationStatusTone(data.status)} /> : null}
          <span className="whitespace-nowrap rounded-md border border-gray-200 px-1.5 py-0.5 text-[11px] text-gray-500">
            Platform administrator view
          </span>
        </header>
      }
      nav={missing ? null : <OrganizationTabNav />}
    >
      {missing ? (
        <div className="mt-6 max-w-xl">
          <AdminNotice
            tone="warning"
            action={
              <Link href={LIST} className={BUTTON_SECONDARY}>
                All organizations
              </Link>
            }
          >
            No organization has this id. It may have been deleted.
          </AdminNotice>
        </div>
      ) : (
        <OrganizationPeriodProvider>
          {read.failed && !data && !onSettings ? (
            <div className="mt-4">
              <AdminNotice
                role="alert"
                action={<RetryButton busy={read.retrying} onRetry={() => void query.refetch()} />}
              >
                The organization could not be read, so its name and status are not shown.
              </AdminNotice>
            </div>
          ) : null}
          {data?.status === 'suspended' ? (
            <div className="mt-4">
              <AdminNotice tone="warning" role="status">
                This organization is suspended. The gateway refuses the sign-ins, the sessions and
                the API keys of its members, except a platform administrator. Restore it on the
                Settings page.
              </AdminNotice>
            </div>
          ) : null}
          <div className="mt-4">{children}</div>
        </OrganizationPeriodProvider>
      )}
    </AdminFrame>
  );
}
