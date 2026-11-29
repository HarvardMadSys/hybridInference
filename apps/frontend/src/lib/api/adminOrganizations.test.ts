import { beforeEach, describe, expect, it, vi } from 'vitest';

const fetchWithAuth = vi.fn();
vi.mock('./client', () => ({
  fetchWithAuth: (...args: unknown[]) => fetchWithAuth(...args),
}));

import {
  attachConnection,
  createOrganization,
  deleteOrganization,
  detachConnection,
  listOrganizations,
  organizationRefusal,
  restoreOrganization,
  setOrganizationLimit,
  setOrganizationRole,
  suspendOrganization,
} from './adminOrganizations';

function answer(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

/** The path and the request of the one call that was made. */
function sent(): { path: string; method: string; body: unknown } {
  expect(fetchWithAuth).toHaveBeenCalledTimes(1);
  const [, path, init] = fetchWithAuth.mock.calls[0] as [unknown, string, RequestInit | undefined];
  return {
    path,
    method: init?.method ?? 'GET',
    body: init?.body ? JSON.parse(init.body as string) : undefined,
  };
}

beforeEach(() => {
  fetchWithAuth.mockReset().mockImplementation(async () => answer(200, { message: 'ok' }));
});

describe('the calls of the platform administrator for organizations', () => {
  it('lists with the names of the parameters of the gateway', async () => {
    await listOrganizations({
      period: '7d',
      status: 'suspended',
      search: 'univ',
      sortBy: 'month_spend',
      order: 'asc',
      limit: 50,
      offset: 100,
    });

    expect(sent().path).toBe(
      '/admin/organizations?period=7d&status=suspended&search=univ&sort_by=month_spend&order=asc&limit=50&offset=100',
    );
  });

  it('lists every organization with no parameter, as before', async () => {
    await listOrganizations({});

    expect(sent()).toEqual({ path: '/admin/organizations', method: 'GET', body: undefined });
  });

  it('makes an organization with a limit in USD, or in the ledger currency', async () => {
    await createOrganization({
      name: 'Example Academy',
      providerIds: ['example-academy'],
      limit: { amount: 500, currency: 'USD' },
    });
    expect(sent()).toEqual({
      path: '/admin/organizations',
      method: 'POST',
      body: { name: 'Example Academy', provider_ids: ['example-academy'], monthly_limit_usd: 500 },
    });

    fetchWithAuth.mockClear();
    await createOrganization({
      name: 'Example Academy',
      providerIds: ['example-academy'],
      limit: { amount: null, currency: 'CNY' },
    });
    expect(sent().body).toEqual({
      name: 'Example Academy',
      provider_ids: ['example-academy'],
      monthly_limit: null,
      currency: 'CNY',
    });
  });

  it('changes the limit, the connections and the role below the organization', async () => {
    await setOrganizationLimit('o 1', { amount: 1500, currency: 'USD' });
    expect(sent()).toEqual({
      path: '/admin/organizations/o%201',
      method: 'PATCH',
      body: { monthly_limit_usd: 1500 },
    });

    fetchWithAuth.mockClear();
    await attachConnection('o-1', 'example academy');
    expect(sent()).toEqual({
      path: '/admin/organizations/o-1/connections/example%20academy',
      method: 'PUT',
      body: undefined,
    });

    fetchWithAuth.mockClear();
    await detachConnection('o-1', 'example-univ');
    expect(sent()).toEqual({
      path: '/admin/organizations/o-1/connections/example-univ',
      method: 'DELETE',
      body: undefined,
    });

    fetchWithAuth.mockClear();
    await setOrganizationRole('o-1', 'u-lei', 'admin', 'my password');
    expect(sent()).toEqual({
      path: '/admin/organizations/o-1/members/u-lei/role',
      method: 'PUT',
      body: { role: 'admin', password: 'my password' },
    });

    fetchWithAuth.mockClear();
    await setOrganizationRole('o-1', 'u-lei', 'member');
    expect(sent().body).toEqual({ role: 'member' });
  });

  it('suspends, restores and deletes, with the body that the delete takes', async () => {
    await suspendOrganization('o-1');
    expect(sent()).toEqual({
      path: '/admin/organizations/o-1/suspend',
      method: 'POST',
      body: undefined,
    });

    fetchWithAuth.mockClear();
    await restoreOrganization('o-1');
    expect(sent().path).toBe('/admin/organizations/o-1/restore');

    fetchWithAuth.mockClear();
    await deleteOrganization('o-1', {
      confirmName: 'Example University',
      disableConnections: false,
      password: 'my password',
    });
    expect(sent()).toEqual({
      path: '/admin/organizations/o-1',
      method: 'DELETE',
      body: {
        confirm_name: 'Example University',
        disable_connections: false,
        password: 'my password',
      },
    });

    fetchWithAuth.mockClear();
    await deleteOrganization('o-1', {
      confirmName: 'Example University',
      disableConnections: true,
    });
    expect(sent().body).toEqual({ confirm_name: 'Example University', disable_connections: true });
  });
});

describe('a refusal of these routes', () => {
  const refusal = {
    error: {
      type: 'organization_error',
      code: 'last_sign_in',
      message:
        'You sign in through an SSO connection of this organization and have no other way to sign in.',
    },
  };

  it('keeps the sentence of the gateway, and its code', async () => {
    fetchWithAuth.mockImplementation(async () => answer(409, refusal));

    const error = await deleteOrganization('o-1', {
      confirmName: 'Example University',
      disableConnections: true,
    }).catch((caught: unknown) => caught);

    expect((error as Error).message).toBe(refusal.error.message);
    expect(organizationRefusal(error)).toBe('last_sign_in');
  });

  it('reads the code also inside a detail envelope', async () => {
    fetchWithAuth.mockImplementation(async () => answer(409, { detail: refusal }));

    const error = await deleteOrganization('o-1', {
      confirmName: 'Example University',
      disableConnections: true,
    }).catch((caught: unknown) => caught);

    expect(organizationRefusal(error)).toBe('last_sign_in');
  });

  it('has no code for an error of the gateway whose code is its status', async () => {
    fetchWithAuth.mockImplementation(async () =>
      answer(404, { error: { message: 'No such organization.', type: 'not_found', code: 404 } }),
    );

    const error = await restoreOrganization('o-gone').catch((caught: unknown) => caught);

    expect((error as Error).message).toBe('No such organization.');
    expect(organizationRefusal(error)).toBeNull();
  });

  it('has no code for a refusal that names none', async () => {
    fetchWithAuth.mockImplementation(async () => answer(404, { detail: 'No such organization.' }));

    const error = await suspendOrganization('o-gone').catch((caught: unknown) => caught);

    expect((error as Error).message).toBe('No such organization.');
    expect(organizationRefusal(error)).toBeNull();
    expect(organizationRefusal(new Error('not one of these'))).toBeNull();
  });
});
