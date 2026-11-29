'use client';

import type { ReactNode } from 'react';
import { AdminNotice } from '@/components/features/admin/AdminPrimitives';
import { useSiteConfig } from '@/components/providers/SiteConfigProvider';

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
        Organizations are turned off on this deployment. To turn them on, remove{' '}
        <code>features.organizations</code> from the site configuration in Admin → Settings, or set
        it to <code>true</code>.
      </AdminNotice>
    </div>
  );
}
