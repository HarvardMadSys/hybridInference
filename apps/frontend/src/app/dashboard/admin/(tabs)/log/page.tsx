import { adminTitle } from '@/config/site-metadata.server';
import { LogTab } from '@/components/features/admin/LogTab';

export const generateMetadata = adminTitle('Log');

export default function Page() {
  return <LogTab />;
}
