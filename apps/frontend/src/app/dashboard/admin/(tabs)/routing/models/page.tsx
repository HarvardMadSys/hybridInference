import { adminTitle } from '@/config/site-metadata.server';
import { ModelsTab } from '@/app/dashboard/admin/ModelsTab';

export const generateMetadata = adminTitle('Models', 'Routing');

export default function Page() {
  return <ModelsTab />;
}
