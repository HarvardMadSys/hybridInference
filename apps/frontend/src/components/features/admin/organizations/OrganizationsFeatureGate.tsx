'use client';

import Link from 'next/link';
import type { ReactNode } from 'react';
import { AdminNotice } from '@/components/features/admin/AdminPrimitives';
import { NOTICE_ACTION } from '@/components/features/admin/adminStyles';
import { useSiteConfig } from '@/components/providers/SiteConfigProvider';

/** Where the switch that turns organizations on is: the site configuration, on General. */
export const SITE_FEATURES_HREF = '/dashboard/admin/settings?tab=general#SITE_CONFIGURATION';

/**
 * Admin's pages of organizations, while the deployment offers them
 * (`features.organizations`). While it has them off, the gateway answers each
 * of their routes with a 404, and a page opened by its address says why in
 * place of reading anything.
 */
export function OrganizationsFeatureGate({ children }: { children: ReactNode }) {
  const { features } = useSiteConfig();
  if (features.organizations) return <>{children}</>;
  return (
    <div className="mt-4">
      <AdminNotice tone="warning" role="status">
        Organizations are turned off on this deployment. To turn them on, use the Organizations
        switch under{' '}
        <Link href={SITE_FEATURES_HREF} className={NOTICE_ACTION}>
          Admin → Settings → General → Site &amp; features
        </Link>
        .
      </AdminNotice>
    </div>
  );
}
