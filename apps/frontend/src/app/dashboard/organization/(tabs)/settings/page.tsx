import { organizationTitle } from '@/config/site-metadata.server';
import { SettingsView } from '@/components/features/organization/SettingsView';

export const generateMetadata = organizationTitle((t) =>
  t('organization.tabs.settings', 'Settings'),
);

export default function Page() {
  return <SettingsView />;
}
