'use client';

import { RecentRequests } from '@/components/features/dashboard/RecentRequests';
import { useT } from '@/components/providers/useT';

export default function RequestsPage() {
  const t = useT();
  return (
    <div className="w-full space-y-6">
      <h1 className="text-2xl font-semibold tracking-tight text-gray-900">
        {t('console.nav.requests', 'Requests')}
      </h1>
      <RecentRequests />
    </div>
  );
}
