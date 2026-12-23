import { adminTitle } from '@/config/site-metadata.server';
import { ProviderSelectionProvider } from '@/components/features/admin/providerSelection';

import { RoutingSectionNav } from '../../RoutingSectionNav';

export const generateMetadata = adminTitle('Routing');

/**
 * Every Routing page shares the section control, and the provider Keys
 * shows: the layout stays mounted between its pages, so a provider chosen on
 * Providers is still chosen on the way back from Routes or Performance.
 */
export default function RoutingLayout({ children }: { children: React.ReactNode }) {
  return (
    <div className="mt-6">
      <RoutingSectionNav />
      <ProviderSelectionProvider>{children}</ProviderSelectionProvider>
    </div>
  );
}
