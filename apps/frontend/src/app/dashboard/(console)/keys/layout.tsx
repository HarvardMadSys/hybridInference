import { consoleTitle } from '@/config/site-metadata.server';

export const generateMetadata = consoleTitle((t) => t('dashboard.keys.title', 'API Keys'));

export default function KeysLayout({ children }: { children: React.ReactNode }) {
  return <>{children}</>;
}
