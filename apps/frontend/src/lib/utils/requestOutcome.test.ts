import { describe, expect, it } from 'vitest';

import { isModelQueuedRequest } from './requestOutcome';

const QUEUED_ERROR =
  "UpstreamModelQueued: 503, message='Service Unavailable', url='http://upstream/v1/chat/completions'";

describe('isModelQueuedRequest', () => {
  it('reads the logged error of an admin row', () => {
    expect(isModelQueuedRequest({ status_code: 503, error: QUEUED_ERROR })).toBe(true);
  });

  it('reads the flag of a row whose error is scrubbed', () => {
    expect(
      isModelQueuedRequest({
        status_code: 503,
        error: 'The model is waiting for a GPU. Retry shortly.',
        model_queued: true,
      }),
    ).toBe(true);
  });

  it('keeps any other 503 an error', () => {
    expect(
      isModelQueuedRequest({
        status_code: 503,
        error: "ClientResponseError: 503, message='Service Unavailable'",
      }),
    ).toBe(false);
    expect(isModelQueuedRequest({ status_code: 503, error: null, model_queued: false })).toBe(
      false,
    );
  });

  it('never marks a successful request', () => {
    expect(isModelQueuedRequest({ status_code: 200, error: QUEUED_ERROR })).toBe(false);
  });
});
