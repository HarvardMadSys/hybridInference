import { redirect } from 'next/navigation';

import { PROVIDERS_PATH } from '@/components/features/admin/providerRoutes';

/** Providers became a section of Routing. An old link or bookmark lands there. */
export default function Page() {
  redirect(PROVIDERS_PATH);
}
