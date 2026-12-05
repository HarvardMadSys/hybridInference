'use client';

import { ModelsSection } from '@/components/features/dashboard/ModelsSection';
import { useT } from '@/components/providers/useT';

export default function ModelsPage() {
  const t = useT();
  return (
    <div className="w-full space-y-6">
      <div>
        <h1 className="text-2xl font-semibold tracking-tight text-gray-900">
          {t('dashboard.models.title', 'Models')}
        </h1>
        <p className="mt-1 text-sm text-gray-500">
          {t('dashboard.models.subtitle', 'Model IDs and token limits for API requests.')}
        </p>
      </div>
      <ModelsSection />
    </div>
  );
}
