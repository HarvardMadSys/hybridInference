import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { getAccessToken, setAccessToken } from '../client';
import {
  createSetupAdmin,
  getSetupStatus,
  isWellFormedSetupCode,
  normalizeSetupCode,
} from '../setup';
import { APIError, getErrorMessage } from '@/lib/utils/errors';

const fetchMock = vi.fn();
const storage = new Map<string, string>();

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

const LOGIN_RESPONSE = {
  access_token: 'header.payload.signature',
  token_type: 'bearer',
  expires_in: 900,
  user: { id: 'u1', email: null, login_name: 'admin', role: 'admin', is_admin: true },
};

beforeEach(() => {
  fetchMock.mockReset();
  storage.clear();
  vi.stubGlobal('fetch', fetchMock);
  vi.stubGlobal('sessionStorage', {
    getItem: (key: string) => storage.get(key) ?? null,
    setItem: (key: string, value: string) => storage.set(key, value),
    removeItem: (key: string) => storage.delete(key),
  });
});

afterEach(() => {
  setAccessToken(null);
  vi.unstubAllGlobals();
});

describe('getSetupStatus', () => {
  it('surfaces any other failure', async () => {
    fetchMock.mockResolvedValueOnce(new Response('<html>bad gateway</html>', { status: 502 }));

    await expect(getSetupStatus()).rejects.toBeInstanceOf(APIError);
  });
});

describe('createSetupAdmin', () => {
  it('posts the request and keeps the session like a login', async () => {
    fetchMock.mockResolvedValueOnce(json(LOGIN_RESPONSE));

    const result = await createSetupAdmin({
      setup_code: 'ABCD-EFGH-JKLM',
      login_name: 'admin',
      password: 'Secret123',
      display_name: 'Ops',
    });

    expect(result.user.login_name).toBe('admin');
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toMatch(/\/auth\/setup\/admin$/);
    expect(init).toMatchObject({ method: 'POST', credentials: 'include' });
    expect(JSON.parse(init.body as string)).toEqual({
      setup_code: 'ABCD-EFGH-JKLM',
      login_name: 'admin',
      password: 'Secret123',
      display_name: 'Ops',
    });
    expect(getAccessToken()).toBe('header.payload.signature');
  });

  // Each in the gateway's envelope, which is what its HTTPException handler
  // answers in production, and as FastAPI's own `{detail}`.
  it.each([
    [403, "That setup code is not valid. Copy the code from the backend's startup log."],
    [409, 'This deployment has already been set up.'],
    [503, 'First-run setup needs a database, and none is available.'],
  ])('keeps the %i status and the server message', async (status, message) => {
    for (const body of [
      { error: { type: 'invalid_request_error', message, code: status } },
      { detail: message },
    ]) {
      fetchMock.mockResolvedValueOnce(json(body, status));

      const error = await createSetupAdmin({
        setup_code: 'ABCD-EFGH-JKLM',
        login_name: 'admin',
        password: 'Secret123',
      }).catch((e: unknown) => e);

      expect(error).toBeInstanceOf(APIError);
      expect((error as APIError).statusCode).toBe(status);
      // Verbatim: not reclassified by keyword ("expired", "token"…) into a
      // login error the page would then mis-explain.
      expect(getErrorMessage(error)).toBe(message);
      expect(getAccessToken()).toBeNull();
    }
  });

  it('reports a rate limit as such', async () => {
    fetchMock.mockResolvedValueOnce(json({ detail: 'Too many setup attempts' }, 429));

    const error = (await createSetupAdmin({
      setup_code: 'ABCD-EFGH-JKLM',
      login_name: 'admin',
      password: 'Secret123',
    }).catch((e: unknown) => e)) as APIError;

    expect(error.statusCode).toBe(429);
    expect(error.code).toBe('RATE_LIMIT_EXCEEDED');
  });
});

describe('setup code input', () => {
  it('leaves a code of the wrong length for validation to report', () => {
    expect(normalizeSetupCode(' abc-def ')).toBe('ABC-DEF');
    expect(isWellFormedSetupCode('ABC-DEF')).toBe(false);
  });
});
