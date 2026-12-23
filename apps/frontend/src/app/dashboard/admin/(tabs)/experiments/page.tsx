import { adminTitle } from '@/config/site-metadata.server';
import { ExperimentsTab } from '../../ExperimentsTab';

export const generateMetadata = adminTitle('Experiments');

export default function ExperimentsAdminPage() {
  return <ExperimentsTab />;
}
