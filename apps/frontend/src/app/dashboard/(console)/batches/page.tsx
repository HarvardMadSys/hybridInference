import { consoleTitle } from '@/config/site-metadata.server';
import { ProtectedRoute } from '@/components/features/auth/ProtectedRoute';
import { BatchesView } from '@/components/features/batches/BatchesView';

export const generateMetadata = consoleTitle((t) => t('batches.title', 'Batches'));

export default function BatchesPage() {
  return (
    <ProtectedRoute>
      <BatchesView />
    </ProtectedRoute>
  );
}
