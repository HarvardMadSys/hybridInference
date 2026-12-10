import { permanentRedirect } from 'next/navigation';

import { ROUTING_PERFORMANCE_PATH } from '@/components/features/admin/routingRoutes';

/** Performance became a section of Routing. An old link or bookmark lands there. */
export default function Page() {
  permanentRedirect(ROUTING_PERFORMANCE_PATH);
}
