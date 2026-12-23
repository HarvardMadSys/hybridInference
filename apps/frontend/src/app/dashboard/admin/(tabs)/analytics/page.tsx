import { adminTitle } from '@/config/site-metadata.server';
import { AnalyticsTab } from '../../AnalyticsTab';

export const generateMetadata = adminTitle('Analytics');

export default function Page() {
  return <AnalyticsTab />;
}
