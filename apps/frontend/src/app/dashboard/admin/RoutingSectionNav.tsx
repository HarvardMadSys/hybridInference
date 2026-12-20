'use client';

import {
  ROUTING_MODELS_PATH,
  ROUTING_NIMBUS_PATH,
  ROUTING_PATH,
  ROUTING_PERFORMANCE_PATH,
  ROUTING_PROVIDERS_PATH,
} from '@/components/features/admin/routingRoutes';
import { AdminSectionNav } from './AdminSectionNav';

/**
 * The Routing tab's pages: the routes, where a model is created and its
 * providers and weights are set; the model catalog with the overrides that
 * apply on top of it; the providers, where one is set up -- the registry and
 * whether routing may use each provider, the keys, and the quotas; and
 * Nimbus admission and provider performance. Each has its own address.
 */
const SECTIONS = [
  { href: ROUTING_PATH, label: 'Routes' },
  { href: ROUTING_MODELS_PATH, label: 'Models' },
  { href: ROUTING_PROVIDERS_PATH, label: 'Providers' },
  { href: ROUTING_NIMBUS_PATH, label: 'Nimbus' },
  { href: ROUTING_PERFORMANCE_PATH, label: 'Performance' },
] as const;

/** The segmented control above every Routing page. */
export function RoutingSectionNav() {
  return (
    <AdminSectionNav
      ariaLabel="Routing sections"
      rootPath={ROUTING_PATH}
      sections={SECTIONS}
      focusRing
      scrollable
    />
  );
}
