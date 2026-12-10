import { describe, expect, it, vi, afterEach } from 'vitest';

import { APIError, getErrorMessage } from '@/lib/utils/errors';
import { jsonOrThrow, safeFetch } from '../client';

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('jsonOrThrow', () => {
  it('returns parsed JSON for ok responses', async () => {
    const resp = new Response(JSON.stringify({ hello: 'world' }), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    });
    await expect(jsonOrThrow<{ hello: string }>(resp)).resolves.toEqual({ hello: 'world' });
  });

  it('carries where to sign in instead, when a refused password sign-in names it', async () => {
    const refusal = (body: unknown) =>
      jsonOrThrow(
        new Response(JSON.stringify(body), {
          status: 401,
          headers: { 'Content-Type': 'application/json' },
        }),
      ).catch((error: unknown) => error);

    await expect(
      refusal({
        detail: 'Invalid email or password',
        sso_sign_in: { provider_name: 'Example University' },
      }),
    ).resolves.toMatchObject({
      code: 'INVALID_CREDENTIALS',
      statusCode: 401,
      details: { sso_sign_in: { provider_name: 'Example University' } },
    });
    // The gateway as it is deployed puts its errors in an `error` envelope; the
    // field is beside it.
    await expect(
      refusal({
        error: { type: 'unknown', message: 'Invalid email or password', code: 401 },
        sso_sign_in: { provider_name: 'Example University' },
      }),
    ).resolves.toMatchObject({
      code: 'INVALID_CREDENTIALS',
      statusCode: 401,
      details: { sso_sign_in: { provider_name: 'Example University' } },
    });
    // A wrong password of any other address has nothing of it.
    const plain = (await refusal({ detail: 'Invalid email or password' })) as {
      code: string;
      details?: Record<string, unknown>;
    };
    expect(plain.code).toBe('INVALID_CREDENTIALS');
    expect(plain.details?.sso_sign_in).toBeUndefined();
    // Nor has a field that does not name a provider.
    const empty = (await refusal({
      detail: 'Invalid email or password',
      sso_sign_in: { provider_name: '' },
    })) as { details?: Record<string, unknown> };
    expect(empty.details?.sso_sign_in).toBeUndefined();
  });

  it('keeps the reason a 409 names by its code, beside its sentence', async () => {
    const refusal = (status: number, body: unknown) =>
      jsonOrThrow(
        new Response(JSON.stringify(body), {
          status,
          headers: { 'Content-Type': 'application/json' },
        }),
      ).catch((error: unknown) => error);
    const sentence = 'This single sign-on belongs to your organization and cannot be disconnected.';

    // As the gateway sends it: the body is the `error` envelope.
    await expect(
      refusal(409, { error: { type: 'organization_identity', message: sentence, code: 409 } }),
    ).resolves.toMatchObject({
      message: sentence,
      statusCode: 409,
      details: { refusal: 'organization_identity' },
    });
    // The type of any other status is a category, not a reason.
    const other = (await refusal(500, {
      error: { type: 'unknown', message: 'Internal error', code: 500 },
    })) as APIError;
    expect(other.details?.refusal).toBeUndefined();
    // Nor is there a code where the body has none.
    const plain = (await refusal(409, { detail: 'Conflict' })) as APIError;
    expect(plain.details?.refusal).toBeUndefined();
  });

  describe('a 409', () => {
    const conflict = (body: unknown) =>
      jsonOrThrow(
        new Response(JSON.stringify(body), {
          status: 409,
          headers: { 'Content-Type': 'application/json' },
        }),
      ).catch((error: unknown) => error);

    it.each([
      // As the gateway sends it, from email and phone sign-up alike.
      [
        {
          error: { type: 'unknown', message: 'Registration failed. Please try again.', code: 409 },
        },
      ],
      // The gateway's handler for its UserAlreadyExistsError names it by its code.
      [{ error_code: 'USER_ALREADY_EXISTS', message: 'Registration failed. Please try again.' }],
    ])('reads sign-up’s conflict as an address already registered: %j', async (body) => {
      const error = await conflict(body);
      expect(error).toMatchObject({ code: 'USER_ALREADY_EXISTS', statusCode: 409 });
      expect(getErrorMessage(error)).toBe('This email is already registered');
    });

    it.each([
      "This account's API keys have expired, so it cannot be given a new one until an " +
        'administrator extends them.',
      "This account's API keys are suspended, so it cannot be given a new one until an " +
        'administrator resumes or revokes them.',
      'You already have 100 active API keys, the most an account may hold. Revoke one, or ' +
        'contact the operator of this deployment if you need more.',
      'This account changed while it was being deleted, so it was not deleted.',
      // Says "already registered", but of a provider, not an address.
      'provider is reserved or already registered',
    ])('of any other rule shows the gateway’s sentence: %s', async (message) => {
      const error = await conflict({ error: { type: 'unknown', message, code: 409 } });
      expect(error).toMatchObject({ code: 'UNKNOWN_ERROR', message, statusCode: 409 });
      expect(getErrorMessage(error)).toBe(message);
    });

    it('without a sentence says that it conflicts, not that the address is taken', async () => {
      const error = await conflict({ error: { type: 'unknown', code: 409 } });
      expect(error).toMatchObject({ code: 'CONFLICT', statusCode: 409 });
      expect(getErrorMessage(error)).toBe(
        'This conflicts with the current state. Please reload and try again',
      );
    });
  });

  it('classifies a non-JSON 504 (edge timeout HTML page) as TIMEOUT_ERROR, not NETWORK_ERROR', async () => {
    const resp = new Response('<html>gateway timeout</html>', {
      status: 504,
      statusText: 'Gateway Timeout',
      headers: { 'Content-Type': 'text/html' },
    });
    await expect(jsonOrThrow(resp)).rejects.toMatchObject({
      code: 'TIMEOUT_ERROR',
      statusCode: 504,
    });
  });

  it('classifies a non-JSON 502 as SERVICE_UNAVAILABLE', async () => {
    const resp = new Response('<html>bad gateway</html>', {
      status: 502,
      statusText: 'Bad Gateway',
      headers: { 'Content-Type': 'text/html' },
    });
    await expect(jsonOrThrow(resp)).rejects.toMatchObject({ code: 'SERVICE_UNAVAILABLE' });
  });

  it('classifies a non-JSON 500 as SERVER_ERROR', async () => {
    const resp = new Response('oops', { status: 500, statusText: 'Internal Server Error' });
    await expect(jsonOrThrow(resp)).rejects.toMatchObject({ code: 'SERVER_ERROR' });
  });

  it('still maps structured backend JSON errors by content', async () => {
    const resp = new Response(JSON.stringify({ error: { message: 'token expired' } }), {
      status: 401,
      headers: { 'Content-Type': 'application/json' },
    });
    await expect(jsonOrThrow(resp)).rejects.toMatchObject({ code: 'TOKEN_EXPIRED' });
  });

  it.each([
    ['error', 400, 'Invalid or expired verification code.'],
    ['error', 503, 'Verification code expired. Please request another code.'],
    ['error', 400, 'Verification token has expired. Please request a new one.'],
    ['detail', 400, 'Verification token has expired. Please request a new one.'],
  ])(
    'shows the server sentence for a %s-shaped %i about an expired code or link, not "session expired"',
    async (shape, status, message) => {
      const body = shape === 'error' ? { error: { message } } : { detail: message };
      const resp = new Response(JSON.stringify(body), {
        status,
        headers: { 'Content-Type': 'application/json' },
      });
      const err = await jsonOrThrow(resp).catch((e: unknown) => e);
      expect(err).toBeInstanceOf(APIError);
      expect(getErrorMessage(err)).toBe(message);
    },
  );

  it('maps a typed { error } 403 whose message names unverified email to EMAIL_NOT_VERIFIED', async () => {
    const resp = new Response(
      JSON.stringify({ error: { message: 'Email not verified. Please verify your email first.' } }),
      { status: 403, headers: { 'Content-Type': 'application/json' } },
    );
    await expect(jsonOrThrow(resp)).rejects.toMatchObject({ code: 'EMAIL_NOT_VERIFIED' });
  });

  it('maps a typed { error } 403 whose message names a suspension to ACCOUNT_SUSPENDED', async () => {
    const resp = new Response(
      JSON.stringify({ error: { message: 'Your account has been suspended.' } }),
      { status: 403, headers: { 'Content-Type': 'application/json' } },
    );
    await expect(jsonOrThrow(resp)).rejects.toMatchObject({ code: 'ACCOUNT_SUSPENDED' });
  });

  it('does NOT map an unrelated typed { error } 403 to EMAIL_NOT_VERIFIED, preserving its message', async () => {
    // Regression: a non-verification typed 403 (e.g. insufficient permissions)
    // must not be blanket-mapped to EMAIL_NOT_VERIFIED — the real message stays
    // visible so the user isn't wrongly told to verify their email.
    const message = 'You do not have permission to access this resource.';
    const resp = new Response(JSON.stringify({ error: { message } }), {
      status: 403,
      headers: { 'Content-Type': 'application/json' },
    });
    await expect(jsonOrThrow(resp)).rejects.toMatchObject({
      code: 'UNKNOWN_ERROR',
      message,
      statusCode: 403,
    });
  });
});

describe('safeFetch', () => {
  it('rethrows a fetch TypeError (real connectivity failure) as NETWORK_ERROR', async () => {
    vi.stubGlobal('fetch', vi.fn().mockRejectedValueOnce(new TypeError('Failed to fetch')));
    await expect(safeFetch('https://example.test/x')).rejects.toMatchObject({
      code: 'NETWORK_ERROR',
    });
  });

  it('passes through a received response unchanged', async () => {
    const resp = new Response('ok', { status: 200 });
    vi.stubGlobal('fetch', vi.fn().mockResolvedValueOnce(resp));
    await expect(safeFetch('https://example.test/x')).resolves.toBe(resp);
  });

  it('does not wrap an APIError that already has a code', async () => {
    const original = new APIError('TOKEN_EXPIRED', 'nope');
    vi.stubGlobal('fetch', vi.fn().mockRejectedValueOnce(original));
    await expect(safeFetch('https://example.test/x')).rejects.toBe(original);
  });

  it('does not wrap an AbortError (intentional cancellation)', async () => {
    const abortError = new Error('The user aborted a request.');
    abortError.name = 'AbortError';
    vi.stubGlobal('fetch', vi.fn().mockRejectedValueOnce(abortError));
    await expect(safeFetch('https://example.test/x')).rejects.toBe(abortError);
  });
});
