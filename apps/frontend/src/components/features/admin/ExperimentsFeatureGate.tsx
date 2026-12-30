'use client';

import Link from 'next/link';
import type { ReactNode } from 'react';
import { AdminNotice } from '@/components/features/admin/AdminPrimitives';
import { NOTICE_ACTION } from '@/components/features/admin/adminStyles';
import { SITE_FEATURES_HREF } from '@/components/features/admin/organizations/OrganizationsFeatureGate';
import { useSiteConfig } from '@/components/providers/SiteConfigProvider';

/**
 * Admin's pages of experiments, while the deployment offers them
 * (`features.experiments`). Experiments are opt-in: until the deployment turns
 * them on, the gateway answers each of their routes with a 404, and a page
 * opened by its address says why in place of reading anything.
 */
export function ExperimentsFeatureGate({ children }: { children: ReactNode }) {
  const { features } = useSiteConfig();
  if (features.experiments) return <>{children}</>;
  return (
    <div className="mt-4">
      <AdminNotice tone="warning" role="status">
        Experiments are not enabled on this deployment. To turn them on, use the Experiments switch
        under{' '}
        <Link href={SITE_FEATURES_HREF} className={NOTICE_ACTION}>
          Admin → Settings → General → Site &amp; features
        </Link>
        .
      </AdminNotice>
    </div>
  );
}
