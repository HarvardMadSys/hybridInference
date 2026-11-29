// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { SiteConfigProvider } from '@/components/providers/SiteConfigProvider';
import { buildTimeSiteConfig } from '@/config/site-config';
import * as api from '@/lib/api/organization';
import { PlatformOrganizationScope } from '@/lib/hooks/organizationScope';
import { APIError } from '@/lib/utils/errors';

vi.mock('@/lib/api/organization', () => ({
  getMemberModels: vi.fn(),
  getOrganization: vi.fn(),
  getOrganizationMember: vi.fn(),
  getOrganizationMembersSummary: vi.fn(),
  getOrganizationOverview: vi.fn(),
  getOrganizationRequestVolume: vi.fn(),
  listOrganizationAudit: vi.fn(),
  listOrganizationMemberUsage: vi.fn(),
  listOrganizationMembers: vi.fn(),
  listOrganizationModelUsage: vi.fn(),
  listOrganizationRequests: vi.fn(),
  removeOrganizationMember: vi.fn(),
  restoreOrganizationMember: vi.fn(),
  revokeMemberKey: vi.fn(),
  setDefaultMemberLimit: vi.fn(),
  setMemberModels: vi.fn(),
  setMemberMonthlyLimit: vi.fn(),
}));

import {
  ORGANIZATION_QUERY_KEY,
  organizationQueryKey,
  useOrganization,
  useOrganizationMember,
  useOrganizationMemberModels,
  useOrganizationMembers,
  useOrganizationMembersSummary,
  useOrganizationModelUsage,
  useOrganizationOverview,
  useOrganizationRefused,
  useOrganizationRequestVolume,
  useRemoveOrganizationMember,
  useRestoreOrganizationMember,
  useRevokeMemberKey,
  useSetDefaultMemberLimit,
  useSetMemberModels,
  useSetMemberMonthlyLimit,
} from './useOrganization';

const SUMMARY: api.MembersSummary = {
  near_limit: { count: 0, top: [] },
  top_spenders_today: { count: 0, top: [] },
};
const QUIET: api.RequestVolumeWindow = { requests: 0, ok: 0, failed: 0, avg_latency_ms: null };
const VOLUME: api.RequestVolume = { hour: QUIET, day: QUIET, week: QUIET, month: QUIET };
const MODELS: api.MemberModels = {
  available: ['glm-4.6'],
  disabled_models: [],
  platform_disabled_models: [],
};

/** The root of the routes of the reader's own organization, which each call is given. */
const OWN = '/user/organization';

function wrapperFor(currency: 'USD' | 'CNY' = 'USD', client?: QueryClient) {
  const queries = client ?? new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <SiteConfigProvider initialConfig={{ ...buildTimeSiteConfig, accounting: { currency } }}>
      <QueryClientProvider client={queries}>{children}</QueryClientProvider>
    </SiteConfigProvider>
  );
  return { client: queries, wrapper };
}

/** The same, inside the pages of one organization that the platform administrator opened. */
function platformWrapperFor(id: string, client?: QueryClient) {
  const inner = wrapperFor('USD', client);
  const wrapper = ({ children }: { children: ReactNode }) => (
    <inner.wrapper>
      <PlatformOrganizationScope id={id}>{children}</PlatformOrganizationScope>
    </inner.wrapper>
  );
  return { client: inner.client, wrapper };
}

beforeEach(() => {
  vi.mocked(api.getOrganization)
    .mockReset()
    .mockResolvedValue({ id: 'o-1' } as api.Organization);
  vi.mocked(api.getOrganizationOverview)
    .mockReset()
    .mockImplementation(async (period) => ({ period }) as api.OrganizationOverview);
  vi.mocked(api.listOrganizationMembers).mockReset().mockResolvedValue({ total: 0, members: [] });
  vi.mocked(api.getOrganizationMember)
    .mockReset()
    .mockResolvedValue({
      member: {},
      days: [],
      models: [],
      requests: [],
    } as unknown as api.MemberDetail);
  vi.mocked(api.listOrganizationModelUsage).mockReset().mockResolvedValue([]);
  vi.mocked(api.setMemberMonthlyLimit).mockReset().mockResolvedValue(undefined);
  vi.mocked(api.setDefaultMemberLimit)
    .mockReset()
    .mockResolvedValue({ id: 'o-1' } as api.Organization);
  vi.mocked(api.removeOrganizationMember).mockReset().mockResolvedValue(undefined);
  vi.mocked(api.restoreOrganizationMember).mockReset().mockResolvedValue(undefined);
  vi.mocked(api.getOrganizationMembersSummary).mockReset().mockResolvedValue(SUMMARY);
  vi.mocked(api.getOrganizationRequestVolume).mockReset().mockResolvedValue(VOLUME);
  vi.mocked(api.getMemberModels).mockReset().mockResolvedValue(MODELS);
  vi.mocked(api.setMemberModels).mockReset().mockResolvedValue(MODELS);
  vi.mocked(api.revokeMemberKey).mockReset().mockResolvedValue(undefined);
});
afterEach(cleanup);

describe('reading the organization', () => {
  it('asks again for another period, and keeps the answer of the one before on screen', async () => {
    const { wrapper } = wrapperFor();
    const { result, rerender } = renderHook(
      ({ period }: { period: api.OrganizationPeriod }) => useOrganizationOverview(period),
      { wrapper, initialProps: { period: '7d' } },
    );
    await waitFor(() => expect(result.current.data?.period).toBe('7d'));

    rerender({ period: '30d' });

    // The page dims the figures it has instead of going blank.
    expect(result.current.data?.period).toBe('7d');
    expect(result.current.isPlaceholderData).toBe(true);
    await waitFor(() => expect(result.current.data?.period).toBe('30d'));
    expect(result.current.isPlaceholderData).toBe(false);
    expect(vi.mocked(api.getOrganizationOverview).mock.calls.map(([period]) => period)).toEqual([
      '7d',
      '30d',
    ]);
  });

  it('asks for the members with the filters it was given', async () => {
    const { wrapper } = wrapperFor();
    const query: api.MemberQuery = { status: 'removed', sortBy: 'today', limit: 50 };
    const { result } = renderHook(() => useOrganizationMembers(query), { wrapper });

    await waitFor(() => expect(result.current.data).toEqual({ total: 0, members: [] }));
    expect(api.listOrganizationMembers).toHaveBeenCalledWith(query, OWN);
  });

  it('asks for one member by its id and the period', async () => {
    const { wrapper } = wrapperFor();
    const { result } = renderHook(() => useOrganizationMember('u-lei', '30d'), { wrapper });

    await waitFor(() => expect(result.current.data).toBeDefined());
    expect(api.getOrganizationMember).toHaveBeenCalledWith('u-lei', '30d', OWN);
  });

  it('asks for the two cards, the request volume and an hourly series', async () => {
    const { wrapper } = wrapperFor();
    const { result } = renderHook(
      () => ({
        summary: useOrganizationMembersSummary(),
        volume: useOrganizationRequestVolume(),
        hourly: useOrganizationOverview('7d', 'hour'),
        daily: useOrganizationOverview('7d'),
      }),
      { wrapper },
    );

    await waitFor(() => expect(result.current.summary.data).toEqual(SUMMARY));
    await waitFor(() => expect(result.current.volume.data).toEqual(VOLUME));
    await waitFor(() => expect(result.current.daily.data).toBeDefined());
    // The series of hours and the series of days of one period are two answers.
    expect(api.getOrganizationOverview).toHaveBeenCalledWith('7d', 'hour', OWN);
    expect(api.getOrganizationOverview).toHaveBeenCalledWith('7d', undefined, OWN);
    expect(api.getOrganizationOverview).toHaveBeenCalledTimes(2);
  });

  it('asks for the models of a member only once it is named', async () => {
    const { wrapper } = wrapperFor();
    const { result, rerender } = renderHook(
      ({ userId }: { userId: string | null }) => useOrganizationMemberModels(userId),
      { wrapper, initialProps: { userId: null as string | null } },
    );
    expect(api.getMemberModels).not.toHaveBeenCalled();

    rerender({ userId: 'u-lei' });

    await waitFor(() => expect(result.current.data).toEqual(MODELS));
    expect(api.getMemberModels).toHaveBeenCalledWith('u-lei', OWN);
  });

  it('asks for nothing while a read is turned off', async () => {
    const { wrapper } = wrapperFor();
    const { result, rerender } = renderHook(
      ({ enabled }: { enabled: boolean }) => useOrganizationModelUsage('7d', enabled),
      { wrapper, initialProps: { enabled: false } },
    );
    await act(async () => {
      await Promise.resolve();
    });
    expect(api.listOrganizationModelUsage).not.toHaveBeenCalled();

    rerender({ enabled: true });
    await waitFor(() => expect(result.current.data).toEqual([]));
    expect(api.listOrganizationModelUsage).toHaveBeenCalledWith('7d', OWN);
  });

  it('keeps the answers of one ledger currency apart from those of another', async () => {
    const usd = wrapperFor('USD');
    const first = renderHook(() => useOrganization(), { wrapper: usd.wrapper });
    await waitFor(() => expect(first.result.current.data).toBeDefined());

    const keys = usd.client
      .getQueryCache()
      .getAll()
      .map((query) => query.queryKey);
    expect(keys).toEqual([['organization', null, 'record', 'USD']]);

    const cny = wrapperFor('CNY');
    const second = renderHook(() => useOrganization(), { wrapper: cny.wrapper });
    await waitFor(() => expect(second.result.current.data).toBeDefined());
    expect(
      cny.client
        .getQueryCache()
        .getAll()
        .map((query) => query.queryKey),
    ).toEqual([['organization', null, 'record', 'CNY']]);
  });
});

describe('changing the organization', () => {
  it('reads everything on screen again after a write, before the write is reported done', async () => {
    const { wrapper } = wrapperFor();
    const { result } = renderHook(
      () => ({
        record: useOrganization(),
        members: useOrganizationMembers({}),
        overview: useOrganizationOverview('7d'),
        save: useSetMemberMonthlyLimit(),
      }),
      { wrapper },
    );
    await waitFor(() => expect(result.current.overview.data).toBeDefined());
    await waitFor(() => expect(result.current.members.data).toBeDefined());
    await waitFor(() => expect(result.current.record.data).toBeDefined());

    await act(async () => {
      await result.current.save.mutateAsync({
        userId: 'u-lei',
        limit: { amount: 90, currency: 'USD' },
      });
    });

    expect(api.setMemberMonthlyLimit).toHaveBeenCalledWith(
      'u-lei',
      { amount: 90, currency: 'USD' },
      OWN,
    );
    // A limit changes the member's row, the organization's totals and the log together.
    expect(api.getOrganization).toHaveBeenCalledTimes(2);
    expect(api.listOrganizationMembers).toHaveBeenCalledTimes(2);
    expect(api.getOrganizationOverview).toHaveBeenCalledTimes(2);
  });

  it('passes each write to its call', async () => {
    const { wrapper } = wrapperFor();
    const { result } = renderHook(
      () => ({
        fallback: useSetDefaultMemberLimit(),
        remove: useRemoveOrganizationMember(),
        restore: useRestoreOrganizationMember(),
        models: useSetMemberModels(),
        revoke: useRevokeMemberKey(),
      }),
      { wrapper },
    );

    await act(async () => {
      await result.current.fallback.mutateAsync({ amount: null, currency: 'CNY' });
      await result.current.remove.mutateAsync('u-mei');
      await result.current.restore.mutateAsync('u-mei');
      await result.current.models.mutateAsync({ userId: 'u-lei', disabledModels: ['glm-4.6'] });
      await result.current.revoke.mutateAsync({ userId: 'u-lei', keyId: 41 });
    });

    expect(api.setDefaultMemberLimit).toHaveBeenCalledWith({ amount: null, currency: 'CNY' }, OWN);
    expect(api.removeOrganizationMember).toHaveBeenCalledWith('u-mei', OWN);
    expect(api.restoreOrganizationMember).toHaveBeenCalledWith('u-mei', OWN);
    expect(api.setMemberModels).toHaveBeenCalledWith('u-lei', ['glm-4.6'], OWN);
    expect(api.revokeMemberKey).toHaveBeenCalledWith('u-lei', 41, OWN);
  });

  it.each([
    [
      'the models of a member',
      () => useSetMemberModels(),
      { userId: 'u-lei', disabledModels: ['glm-4.6'] },
    ],
    ['the revoking of a key', () => useRevokeMemberKey(), { userId: 'u-lei', keyId: 41 }],
  ] as const)(
    'reads every answer of the organization again after %s',
    async (_name, useWrite, variables) => {
      const { client, wrapper } = wrapperFor();
      const invalidate = vi.spyOn(client, 'invalidateQueries');
      const { result } = renderHook(
        () => ({
          member: useOrganizationMember('u-lei', '30d'),
          models: useOrganizationMemberModels('u-lei'),
          summary: useOrganizationMembersSummary(),
          write: useWrite(),
        }),
        { wrapper },
      );
      await waitFor(() => expect(result.current.member.data).toBeDefined());
      await waitFor(() => expect(result.current.models.data).toBeDefined());
      await waitFor(() => expect(result.current.summary.data).toBeDefined());

      await act(async () => {
        await (result.current.write.mutateAsync as (input: unknown) => Promise<unknown>)(variables);
      });

      // The whole prefix of the organization: the member, its models, the cards
      // and the log change together.
      expect(invalidate).toHaveBeenCalledWith({ queryKey: ['organization', null] });
      expect(ORGANIZATION_QUERY_KEY).toEqual(['organization']);
      expect(api.getOrganizationMember).toHaveBeenCalledTimes(2);
      expect(api.getMemberModels).toHaveBeenCalledTimes(2);
      expect(api.getOrganizationMembersSummary).toHaveBeenCalledTimes(2);
    },
  );

  it('reads nothing again when the write is refused, and passes the refusal on', async () => {
    vi.mocked(api.removeOrganizationMember).mockRejectedValue(
      new Error('An administrator cannot be removed here.'),
    );
    const { wrapper } = wrapperFor();
    const { result } = renderHook(
      () => ({ record: useOrganization(), remove: useRemoveOrganizationMember() }),
      { wrapper },
    );
    await waitFor(() => expect(result.current.record.data).toBeDefined());

    await act(async () => {
      await expect(result.current.remove.mutateAsync('u-yu')).rejects.toThrow(
        'An administrator cannot be removed here.',
      );
    });

    expect(api.getOrganization).toHaveBeenCalledTimes(1);
  });
});

describe('an organization that the platform administrator opened', () => {
  it('reads it below /admin/organizations/{id}', async () => {
    const { wrapper } = platformWrapperFor('o-2');
    const { result } = renderHook(
      () => ({ record: useOrganization(), overview: useOrganizationOverview('30d') }),
      { wrapper },
    );
    await waitFor(() => expect(result.current.overview.data).toBeDefined());

    expect(api.getOrganization).toHaveBeenCalledWith('/admin/organizations/o-2');
    expect(api.getOrganizationOverview).toHaveBeenCalledWith(
      '30d',
      undefined,
      '/admin/organizations/o-2',
    );
  });

  it('keeps the answers of two organizations apart, and apart from those of its own', async () => {
    vi.mocked(api.getOrganization).mockImplementation(
      async (root) => ({ id: root, name: `name of ${root}` }) as api.Organization,
    );
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });

    const first = renderHook(() => useOrganization(), {
      wrapper: platformWrapperFor('o-1', client).wrapper,
    });
    await waitFor(() => expect(first.result.current.data).toBeDefined());
    const second = renderHook(() => useOrganization(), {
      wrapper: platformWrapperFor('o-2', client).wrapper,
    });
    await waitFor(() => expect(second.result.current.data).toBeDefined());
    const own = renderHook(() => useOrganization(), { wrapper: wrapperFor('USD', client).wrapper });
    await waitFor(() => expect(own.result.current.data).toBeDefined());

    expect(second.result.current.data?.name).toBe('name of /admin/organizations/o-2');
    expect(own.result.current.data?.name).toBe('name of /user/organization');
    expect(
      client
        .getQueryCache()
        .getAll()
        .map((query) => query.queryKey),
    ).toEqual([
      ['organization', 'o-1', 'record', 'USD'],
      ['organization', 'o-2', 'record', 'USD'],
      ['organization', null, 'record', 'USD'],
    ]);
  });

  it('sends a write below its root, and reads again that organization and the accounts of Admin → Users', async () => {
    const { client, wrapper } = platformWrapperFor('o-2');
    const invalidate = vi.spyOn(client, 'invalidateQueries');
    const { result } = renderHook(() => useRemoveOrganizationMember(), { wrapper });

    await act(async () => {
      await result.current.mutateAsync('u-mei');
    });

    expect(api.removeOrganizationMember).toHaveBeenCalledWith('u-mei', '/admin/organizations/o-2');
    expect(invalidate.mock.calls.map(([filters]) => filters?.queryKey)).toEqual([
      ['organization', 'o-2'],
      ['admin', 'users'],
      // The organization may also be the reader's own.
      ['organization', null],
    ]);
    expect(organizationQueryKey('o-2')).toEqual(['organization', 'o-2']);
  });

  it('does not tell the console of the reader that its own role went', async () => {
    vi.mocked(api.getOrganization).mockRejectedValue(
      new APIError('FORBIDDEN', 'Admin access required.', 403),
    );
    const onRefused = vi.fn();
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    renderHook(() => useOrganizationRefused(onRefused), {
      wrapper: wrapperFor('USD', client).wrapper,
    });
    const opened = renderHook(() => useOrganization(), {
      wrapper: platformWrapperFor('o-2', client).wrapper,
    });
    await waitFor(() => expect(opened.result.current.isError).toBe(true));

    expect(onRefused).not.toHaveBeenCalled();
  });
});

describe('a read of the organization that the gateway refuses with a 403', () => {
  const refusal = () =>
    new APIError('FORBIDDEN', 'Organization administrator access required.', 403);

  it('is told, from any read of the console, once for each refused read', async () => {
    vi.mocked(api.getOrganizationMembersSummary).mockRejectedValue(refusal());
    const onRefused = vi.fn();
    const { wrapper } = wrapperFor();
    renderHook(
      () => {
        useOrganizationRefused(onRefused);
        return useOrganizationMembersSummary();
      },
      { wrapper },
    );

    await waitFor(() => expect(onRefused).toHaveBeenCalledTimes(1));
  });

  it('is told of a change of the console that the gateway refuses, as of a save in an open dialog', async () => {
    vi.mocked(api.setMemberMonthlyLimit).mockRejectedValue(refusal());
    const onRefused = vi.fn();
    const { wrapper } = wrapperFor();
    const { result } = renderHook(
      () => {
        useOrganizationRefused(onRefused);
        return useSetMemberMonthlyLimit();
      },
      { wrapper },
    );

    await act(async () => {
      await result.current
        .mutateAsync({ userId: 'u-1', limit: { amount: 10, currency: 'USD' } })
        .catch(() => undefined);
    });

    expect(onRefused).toHaveBeenCalledTimes(1);
  });

  it('is not told of another failure, of a read outside the console, or while it is off', async () => {
    vi.mocked(api.getOrganization).mockRejectedValue(
      new APIError('SERVER_ERROR', 'Database not available', 500),
    );
    const onRefused = vi.fn();
    const { client, wrapper } = wrapperFor();
    const { result } = renderHook(
      () => {
        useOrganizationRefused(onRefused);
        return useOrganization();
      },
      { wrapper },
    );
    await waitFor(() => expect(result.current.isError).toBe(true));
    await client
      .fetchQuery({ queryKey: ['account'], queryFn: () => Promise.reject(refusal()) })
      .catch(() => undefined);
    // Nor of a change outside the console, refused the same way.
    await client
      .getMutationCache()
      .build(client, { mutationKey: ['account'], mutationFn: () => Promise.reject(refusal()) })
      .execute(undefined)
      .catch(() => undefined);

    vi.mocked(api.getOrganizationMembersSummary).mockRejectedValue(refusal());
    const off = vi.fn();
    const { result: offResult } = renderHook(
      () => {
        useOrganizationRefused(off, false);
        return useOrganizationMembersSummary();
      },
      { wrapper: wrapperFor().wrapper },
    );
    await waitFor(() => expect(offResult.current.isError).toBe(true));

    expect(onRefused).not.toHaveBeenCalled();
    expect(off).not.toHaveBeenCalled();
  });
});
