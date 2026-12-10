import { permanentRedirect } from 'next/navigation';

import { ROUTING_PROVIDERS_PATH } from '@/components/features/admin/routingRoutes';

/** Providers became a section of Routing. An old link or bookmark lands there. */
export default function Page() {
  permanentRedirect(ROUTING_PROVIDERS_PATH);
}
