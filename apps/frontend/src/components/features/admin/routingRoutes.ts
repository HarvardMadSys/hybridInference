/** Addresses of the admin Routing tab's pages, shared by its section control and links into it. */
export const ROUTING_PATH = '/dashboard/admin/routing';
/** The model catalog, and the per-model overrides that apply on top of it. */
export const ROUTING_MODELS_PATH = `${ROUTING_PATH}/models`;
/** The provider registry, with each provider's routing switch, then its keys and quotas. */
export const ROUTING_PROVIDERS_PATH = `${ROUTING_PATH}/providers`;
/** The admission processes that manage SGLang engines. */
export const ROUTING_NIMBUS_PATH = `${ROUTING_PATH}/nimbus`;
/** How each model's providers perform: latency, errors, cache hits and throughput. */
export const ROUTING_PERFORMANCE_PATH = `${ROUTING_PATH}/performance`;

/** The query parameter that names the model Routes opens on. */
export const ROUTING_MODEL_PARAM = 'model';

/** Routes, opened on one model: where its routes, and what each accepts, are edited. */
export function routingModelPath(modelId: string) {
  return `${ROUTING_PATH}?${new URLSearchParams({ [ROUTING_MODEL_PARAM]: modelId })}`;
}
