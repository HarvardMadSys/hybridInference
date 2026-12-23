import { consoleTitle } from '@/config/site-metadata.server';

export const generateMetadata = consoleTitle((t) => t('console.nav.requests', 'Requests'));

export default function RequestsLayout({ children }: { children: React.ReactNode }) {
  return <>{children}</>;
}
