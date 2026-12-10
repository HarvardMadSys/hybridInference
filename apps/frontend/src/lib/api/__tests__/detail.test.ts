import { describe, expect, it } from 'vitest';

import { getErrorMessage } from '@/lib/utils/errors';

import { apiErrorFromResponse, describeErrorBody } from '../detail';

/** The gateway's 422 body for `message`. */
function gateway(message: string) {
  return { error: { type: 'validation_error', message, code: 422 } };
}

describe('describeErrorBody', () => {
  it("reads the fields of the gateway's validation error, which has no reasons", () => {
    expect(describeErrorBody(gateway('Invalid request: body.password'))).toEqual({
      message: 'Invalid request: body.password',
      fields: { password: '' },
    });
    expect(
      describeErrorBody(gateway('Invalid request: body.login_name, body.setup_code')).fields,
    ).toEqual({ login_name: '', setup_code: '' });
  });

  it('names the innermost field of a nested path, as for a FastAPI detail list', () => {
    expect(
      describeErrorBody(
        gateway('Invalid request: body.items.0.name, body.items.1.name, query.limit'),
      ).fields,
    ).toEqual({ name: '', limit: '' });
  });

  it('names no field for an error about the whole body', () => {
    expect(describeErrorBody(gateway('Invalid request: body')).fields).toEqual({});
    expect(describeErrorBody(gateway('Invalid request')).fields).toEqual({});
  });

  it('reads nothing into a sentence that only starts like one', () => {
    expect(describeErrorBody({ error: { message: 'Invalid request: model is required' } })).toEqual(
      { message: 'Invalid request: model is required', fields: {} },
    );
  });

  it("keeps FastAPI's own reasons, without pydantic's prefix", () => {
    expect(
      describeErrorBody({
        detail: [
          { loc: ['body', 'password'], msg: 'Value error, Password must contain a number' },
          { loc: ['body', 'login_name'], msg: 'String should match pattern' },
        ],
      }),
    ).toEqual({
      message: 'password: Password must contain a number; login_name: String should match pattern',
      fields: {
        password: 'Password must contain a number',
        login_name: 'String should match pattern',
      },
    });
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

  it('codes any other refusal by its status alone', async () => {
    const error = await apiErrorFromResponse(
      response(403, { error_code: 'ACCOUNT_SUSPENDED', detail: 'Not now.' }),
    );

    expect(error.code).toBe('HTTP_403');
    expect(getErrorMessage(error)).toBe('Not now.');
  });
});
