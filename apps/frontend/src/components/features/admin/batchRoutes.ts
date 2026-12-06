/** Addresses of the admin Batches tab's pages, shared by its section control and links into it. */
export const BATCHES_PATH = '/dashboard/admin/batches';
/** The requests the batch worker ran, which Recent Requests leaves out. `?batch=<id>` or `?from=&to=` narrows it. */
export const BATCH_REQUESTS_PATH = `${BATCHES_PATH}/requests`;
/** Where on-demand models wait for capacity: a host's scheduler queue (`MODEL_QUEUE_STATUS_URL`). */
export const MODEL_QUEUE_PATH = `${BATCHES_PATH}/queue`;
/** Lab GPUs that run batch work only and give it up on demand: their switches and live status. */
export const LAB_MACHINES_PATH = `${BATCHES_PATH}/lab`;
