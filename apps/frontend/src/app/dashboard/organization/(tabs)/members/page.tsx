import { organizationTitle } from '@/config/site-metadata.server';
import { MembersView } from '@/components/features/organization/MembersView';

export const generateMetadata = organizationTitle((t) => t('organization.tabs.members', 'Members'));

export default function Page() {
  return <MembersView />;
}
