import { adminTitle } from '@/config/site-metadata.server';
import { BatchModelsTab } from '@/components/features/admin/BatchModelsTab';

export const generateMetadata = adminTitle('Models', 'Batches');

export default function Page() {
  return <BatchModelsTab />;
}
