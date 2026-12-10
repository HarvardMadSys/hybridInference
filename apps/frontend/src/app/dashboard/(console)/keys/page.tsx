'use client';

import { ApiKeyManager } from '@/components/features/dashboard/ApiKeyManager';
import { useBranding } from '@/components/providers/SiteConfigProvider';
import { useT } from '@/components/providers/useT';
import { fill } from '@/lib/utils/interpolate';

export default function KeysPage() {
  const t = useT();
  const branding = useBranding();
  return (
    <div className="w-full space-y-6">
      <div>
        <h1 className="text-2xl font-semibold tracking-tight text-gray-900">
          {t('dashboard.keys.title', 'API Keys')}
        </h1>
        <p className="mt-1 text-sm text-gray-500">
          {fill(
            t(
              'dashboard.keys.subtitle',
              'Manage keys used to authenticate requests to the {app_name} API.',
            ),
            { app_name: branding.appName },
          )}
        </p>
      </div>
      <ApiKeyManager />
    </div>
  );
}
