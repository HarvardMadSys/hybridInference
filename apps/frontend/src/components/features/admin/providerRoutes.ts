import { ROUTING_PERFORMANCE_PATH, ROUTING_PROVIDERS_PATH } from './routingRoutes';

/**
 * Addresses of the provider pages, which are sections of the Routing tab:
 * Routing → Providers and Routing → Performance. They were a Providers tab of
 * their own, at /dashboard/admin/providers; an old link there lands here.
 */
export const PROVIDERS_PATH = ROUTING_PROVIDERS_PATH;
/**
 * The Providers page's sections below the registry. Keys, Quotas and
 * Availability were pages of their own; an old link to one lands on its
 * section here.
 */
export const PROVIDER_KEYS_ANCHOR = 'keys';
export const PROVIDER_QUOTAS_ANCHOR = 'quotas';
/** How each model's providers perform: latency, errors, cache hits and throughput. */
export const PROVIDER_PERFORMANCE_PATH = ROUTING_PERFORMANCE_PATH;
