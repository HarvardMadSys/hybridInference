import { redirect } from 'next/navigation';

import { PROVIDER_PERFORMANCE_PATH } from '@/components/features/admin/providerRoutes';

/** Performance became a section of Routing. An old link or bookmark lands there. */
export default function Page() {
  redirect(PROVIDER_PERFORMANCE_PATH);
}
