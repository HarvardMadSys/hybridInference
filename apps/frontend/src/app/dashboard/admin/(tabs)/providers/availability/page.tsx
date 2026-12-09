import { permanentRedirect } from 'next/navigation';

import { ROUTING_PROVIDERS_PATH } from '@/components/features/admin/routingRoutes';

/**
 * Availability became the registry's Routing column on Routing → Providers.
 * An old link or bookmark lands there.
 */
export default function Page() {
  permanentRedirect(ROUTING_PROVIDERS_PATH);
}
