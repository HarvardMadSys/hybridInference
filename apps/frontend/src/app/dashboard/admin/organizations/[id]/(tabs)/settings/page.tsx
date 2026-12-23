import { adminTitle } from '@/config/site-metadata.server';
import { SettingsView } from '@/components/features/organization/SettingsView';

export const generateMetadata = adminTitle('Settings', 'Organizations');

/** The same page as in the organization console, for the organization of the path. */
export default function Page() {
  return <SettingsView />;
}
