/**
 * How the gateway logs an on-demand upstream's "model queued" 503: the
 * backend's `serving.exceptions.MODEL_QUEUED_ERROR_PREFIX`
 * (`format_exception_for_db` prefixes the class name). The model's deployment
 * was waiting for capacity, a GPU job queued for a node, and nothing ran; a
 * batch puts the item back without spending an attempt. Any other 503 is
 * still an error.
 */
export const MODEL_QUEUED_ERROR_PREFIX = 'UpstreamModelQueued:';

/** The fields of a logged request that say how it ended. */
export interface RequestOutcomeFields {
  status_code?: number | null;
  /** The logged error: the operator's text on admin lists, scrubbed for a user. */
  error?: string | null;
  /** Set by the endpoints whose `error` is scrubbed and no longer says so. */
  model_queued?: boolean | null;
}

/**
 * Whether a logged request was an upstream "model queued" answer: a wait for
 * capacity, to show as such and not as a failed request.
 */
export function isModelQueuedRequest(req: RequestOutcomeFields): boolean {
  if (req.status_code != null && req.status_code >= 200 && req.status_code < 400) return false;
  return req.model_queued === true || (req.error?.startsWith(MODEL_QUEUED_ERROR_PREFIX) ?? false);
}
