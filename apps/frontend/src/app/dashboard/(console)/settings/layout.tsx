import { consoleTitle } from '@/config/site-metadata.server';

export const generateMetadata = consoleTitle((t) => t('console.nav.settings', 'Settings'));

export default function SettingsLayout({ children }: { children: React.ReactNode }) {
  return <>{children}</>;
}
