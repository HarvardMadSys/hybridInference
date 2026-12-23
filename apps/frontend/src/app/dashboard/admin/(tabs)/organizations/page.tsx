import { adminTitle } from '@/config/site-metadata.server';
import { OrganizationsFeatureGate } from '@/components/features/admin/organizations/OrganizationsFeatureGate';
import { OrganizationsAdmin } from '../../organizations/OrganizationsAdmin';

export const generateMetadata = adminTitle('Organizations');

export default function AdminOrganizationsPage() {
  return (
    <OrganizationsFeatureGate>
      <OrganizationsAdmin />
    </OrganizationsFeatureGate>
  );
}
