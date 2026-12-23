import { adminTitle } from '@/config/site-metadata.server';
import { ProvidersOverviewPage } from '@/components/features/admin/ProvidersTab';

export const generateMetadata = adminTitle('Providers', 'Routing');

export default function Page() {
  return <ProvidersOverviewPage />;
}
