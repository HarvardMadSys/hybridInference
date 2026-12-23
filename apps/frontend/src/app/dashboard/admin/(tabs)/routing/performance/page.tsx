import { adminTitle } from '@/config/site-metadata.server';
import { PerformanceTab } from '@/components/features/admin/PerformanceTab';

export const generateMetadata = adminTitle('Performance', 'Routing');

export default function Page() {
  return <PerformanceTab />;
}
