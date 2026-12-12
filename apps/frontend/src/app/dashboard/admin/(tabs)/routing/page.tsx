'use client';

import { useSearchParams } from 'next/navigation';

import { ROUTING_MODEL_PARAM } from '@/components/features/admin/routingRoutes';

import { RoutingTab } from '../../RoutingTab';

/**
 * Routing → Routes. `?model=<id>` opens it on one model, as each model's card
 * on Models links it.
 */
export default function RoutingAdminPage() {
  const params = useSearchParams();
  return <RoutingTab initialModel={params?.get(ROUTING_MODEL_PARAM) ?? ''} />;
}
