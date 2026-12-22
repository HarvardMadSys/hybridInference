'use client';

import { useSearchParams } from 'next/navigation';

import { RequestsTab } from '@/components/features/admin/RequestsTab';

/**
 * The Request log: each attempt the batch worker sent, which Recent Requests
 * leaves out. `?batch=<id>` opens it on one batch (the link in a batch's details);
 * `?model=<id>` on one model, matched exactly, and `?outcome=errors` on the
 * failed attempts (the "See the errors" link of a model paused after errors,
 * on Models and on its batches);
 * `?from=<instant>&to=<instant>` on one stretch (a Request volume bar's).
 */
export default function Page() {
  const params = useSearchParams();
  return (
    <RequestsTab
      source="batch"
      initialBatchId={params?.get('batch') ?? ''}
      initialModel={params?.get('model') ?? ''}
      initialOutcome={params?.get('outcome') ?? ''}
      initialWindowStart={params?.get('from') ?? ''}
      initialWindowEnd={params?.get('to') ?? ''}
    />
  );
}
