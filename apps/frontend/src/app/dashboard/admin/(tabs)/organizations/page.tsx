'use client';

import { OrganizationsFeatureGate } from '@/components/features/admin/organizations/OrganizationsFeatureGate';
import { OrganizationsAdmin } from '../../organizations/OrganizationsAdmin';

export default function AdminOrganizationsPage() {
  return (
    <OrganizationsFeatureGate>
      <OrganizationsAdmin />
    </OrganizationsFeatureGate>
  );
}
