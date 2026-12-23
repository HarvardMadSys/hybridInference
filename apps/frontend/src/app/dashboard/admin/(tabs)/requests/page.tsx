import { adminTitle } from '@/config/site-metadata.server';
import { RequestsTab } from '@/components/features/admin/RequestsTab';

export const generateMetadata = adminTitle('Recent Requests');

export default function Page() {
  return <RequestsTab />;
}
