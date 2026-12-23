import { consoleTitle } from '@/config/site-metadata.server';
import { ProtectedRoute } from '@/components/features/auth/ProtectedRoute';
import { DashboardView } from '@/components/features/dashboard/DashboardView';

export const generateMetadata = consoleTitle((t) => t('dashboard.title', 'Dashboard'));

export default function DashboardPage() {
  return (
    <ProtectedRoute>
      <DashboardView />
    </ProtectedRoute>
  );
}
