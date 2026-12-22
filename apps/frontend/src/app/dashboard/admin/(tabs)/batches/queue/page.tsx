import { redirect } from 'next/navigation';

import { BATCH_MODELS_PATH } from '@/components/features/admin/batchRoutes';

/** The model queue became part of Batches → Models. An old link or bookmark lands there. */
export default function Page() {
  redirect(BATCH_MODELS_PATH);
}
