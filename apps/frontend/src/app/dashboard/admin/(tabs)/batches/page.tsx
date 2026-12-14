'use client';

import { useSearchParams } from 'next/navigation';

import { BatchesTab } from '@/components/features/admin/BatchesTab';

/**
 * Admin → Batches → Batches. `?batch=<id>` opens that batch's details, as
 * the Request log links back to it.
 */
export default function Page() {
  const params = useSearchParams();
  return <BatchesTab initialBatchId={params?.get('batch') ?? ''} />;
}
