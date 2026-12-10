/** Addresses of the admin Routing tab's pages, shared by its section control and links into it. */
export const ROUTING_PATH = '/dashboard/admin/routing';
/** The model catalog, and the per-model overrides that apply on top of it. */
export const ROUTING_MODELS_PATH = `${ROUTING_PATH}/models`;
/** The provider registry, with each provider's routing switch, then its keys and quotas. */
export const ROUTING_PROVIDERS_PATH = `${ROUTING_PATH}/providers`;
/** How each model's providers perform: latency, errors, cache hits and throughput. */
export const ROUTING_PERFORMANCE_PATH = `${ROUTING_PATH}/performance`;
