import { organizationTitle } from '@/config/site-metadata.server';
import { UsageView } from '@/components/features/organization/UsageView';

export const generateMetadata = organizationTitle((t) => t('organization.tabs.usage', 'Usage'));

export default function Page() {
  return <UsageView />;
}
