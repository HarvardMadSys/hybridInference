import { consoleTitle } from '@/config/site-metadata.server';

export const generateMetadata = consoleTitle((t) => t('meta.key.title', 'API key details'));

export default function KeyDetailLayout({ children }: { children: React.ReactNode }) {
  return <>{children}</>;
}
