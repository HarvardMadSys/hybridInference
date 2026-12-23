import { consoleTitle } from '@/config/site-metadata.server';

export const generateMetadata = consoleTitle((t) => t('dashboard.models.title', 'Models'));

export default function ModelsLayout({ children }: { children: React.ReactNode }) {
  return <>{children}</>;
}
