import { ADMIN_SETTINGS_PATH } from '@/components/features/configuration/paths';

/** Addresses of the admin Batches tab's pages, shared by its section control and links into it. */
export const BATCHES_PATH = '/dashboard/admin/batches';
/** Each model with batch work: whether it moves and why not, and where on-demand GPU jobs stand. */
export const BATCH_MODELS_PATH = `${BATCHES_PATH}/models`;
/**
 * The requests the batch worker ran, which Recent Requests leaves out.
 * `?batch=<id>`, `?model=<id>`, `?outcome=errors` or `?from=&to=` narrows it.
 */
export const BATCH_REQUESTS_PATH = `${BATCHES_PATH}/requests`;
/** Lab GPUs that run batch work only and give it up on demand: their switches and live status. */
export const LAB_MACHINES_PATH = `${BATCHES_PATH}/lab`;
/** Admin → Settings → Batches: whether batch work runs, and each model's batch limit. */
export const BATCH_SETTINGS_PATH = `${ADMIN_SETTINGS_PATH}?tab=batches`;

/** A batch on the Batches page, its details open. */
export function batchDetailsHref(batchId: string): string {
  return `${BATCHES_PATH}?batch=${encodeURIComponent(batchId)}`;
}

/** The Request log narrowed to one batch. */
export function batchRequestLogHref(batchId: string): string {
  return `${BATCH_REQUESTS_PATH}?batch=${encodeURIComponent(batchId)}`;
}

/** The Request log narrowed to one model's errors, across batches. */
export function batchModelErrorsHref(modelId: string): string {
  return `${BATCH_REQUESTS_PATH}?model=${encodeURIComponent(modelId)}&outcome=errors`;
}
