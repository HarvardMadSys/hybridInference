import { consoleTitle } from '@/config/site-metadata.server';

export const generateMetadata = consoleTitle((t) => t('batches.create.title', 'Create a batch'));

export default function NewBatchLayout({ children }: { children: React.ReactNode }) {
  return <>{children}</>;
}
