import { adminTitle } from '@/config/site-metadata.server';
import { LabMachinesTab } from '@/components/features/admin/LabMachinesTab';

export const generateMetadata = adminTitle('Lab machines', 'Batches');

export default function Page() {
  return <LabMachinesTab />;
}
