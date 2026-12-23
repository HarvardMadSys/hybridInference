import { organizationTitle } from '@/config/site-metadata.server';
import { OverviewView } from '@/components/features/organization/OverviewView';

export const generateMetadata = organizationTitle((t) =>
  t('organization.tabs.overview', 'Overview'),
);

export default function Page() {
  return <OverviewView />;
}
