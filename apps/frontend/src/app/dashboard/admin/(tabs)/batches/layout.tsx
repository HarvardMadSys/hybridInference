import { adminTitle } from '@/config/site-metadata.server';
import { BatchesSectionNav } from '../../BatchesSectionNav';
import {
  BatchHealthProvider,
  BatchProblemsBanner,
} from '@/components/features/admin/batchHealthContext';

export const generateMetadata = adminTitle('Batches');

/**
 * The Batches pages share one section control, one read of what batch work
 * is doing now, and one banner for the faults that stop it everywhere.
 */
export default function BatchesLayout({ children }: { children: React.ReactNode }) {
  return (
    <BatchHealthProvider>
      <div className="mt-6">
        <BatchProblemsBanner />
        <BatchesSectionNav />
        {children}
      </div>
    </BatchHealthProvider>
  );
}
