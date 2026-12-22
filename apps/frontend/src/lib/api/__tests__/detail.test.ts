import { describe, expect, it } from 'vitest';

import { getErrorMessage } from '@/lib/utils/errors';

import { apiErrorFromResponse, describeErrorBody } from '../detail';

describe('describeErrorBody', () => {
  it('reads nothing into a sentence that only starts like one', () => {
    expect(describeErrorBody({ error: { message: 'Invalid request: model is required' } })).toEqual(
      { message: 'Invalid request: model is required', fields: {} },
    );
  });
});

describe('apiErrorFromResponse', () => {
  function response(status: number, body: unknown) {
    return new Response(JSON.stringify(body), {
      status,
      headers: { 'Content-Type': 'application/json' },
    });
  }

  it('keeps the code of a refusal the console answers, and shows its sentence', async () => {
    // The gateway's body for AdminConfirmationRequiredError.
    const message =
      'Approving ann@example.test with the internal role needs your confirmation: your password, ' +
      'or the code or single sign-on your account confirms with.';
    const error = await apiErrorFromResponse(
      response(403, { error_code: 'ADMIN_CONFIRMATION_REQUIRED', message, detail: message }),
    );

    expect(error.code).toBe('ADMIN_CONFIRMATION_REQUIRED');
    expect(error.statusCode).toBe(403);
    expect(error.message).toBe(message);
    expect(getErrorMessage(error)).toBe(message);
  });
});
