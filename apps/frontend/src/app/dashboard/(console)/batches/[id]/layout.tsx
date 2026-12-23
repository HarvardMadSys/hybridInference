import { consoleTitle } from '@/config/site-metadata.server';

export const generateMetadata = consoleTitle((t) => t('meta.batch.title', 'Batch details'));

export default function BatchDetailLayout({ children }: { children: React.ReactNode }) {
  return <>{children}</>;
}
