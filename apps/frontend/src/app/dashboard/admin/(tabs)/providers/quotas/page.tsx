import { permanentRedirect } from 'next/navigation';

import { PROVIDER_QUOTAS_ANCHOR } from '@/components/features/admin/providerRoutes';
import { ROUTING_PROVIDERS_PATH } from '@/components/features/admin/routingRoutes';

/** Quotas became a section of Routing → Providers. An old link or bookmark lands there. */
export default function Page() {
  permanentRedirect(`${ROUTING_PROVIDERS_PATH}#${PROVIDER_QUOTAS_ANCHOR}`);
}
