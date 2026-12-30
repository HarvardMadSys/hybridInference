import '@testing-library/jest-dom/vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import UsersTab from './index';
import { SiteConfigProvider } from '@/components/providers/SiteConfigProvider';
import { buildTimeSiteConfig } from '@/config/site-config';
import { getBulkUsageTotals, listUsers, type AdminUser } from '@/lib/api/admin';

vi.mock('next/navigation', () => {
  const search = new URLSearchParams();
  const router = { replace: vi.fn() };
  return {
    useSearchParams: () => search,
    useRouter: () => router,
    usePathname: () => '/dashboard/admin/users',
  };
});
vi.mock('@/lib/api/admin', () => ({
  listUsers: vi.fn(),
  getBulkUsageTotals: vi.fn(),
  listAdminOrganizations: vi.fn(async () => []),
  listJoinCodes: vi.fn(),
  listUserTags: vi.fn(),
}));
vi.mock('./SummaryCards', () => ({ SummaryCards: () => null }));
vi.mock('./UserTagsPanel', () => ({ UserTagsPanel: () => null }));
vi.mock('./SavedViews', () => ({ SavedViews: () => null }));
vi.mock('./FilterBar', () => ({ FilterBar: () => null }));
vi.mock('./hooks/useUserCostHistory', () => ({ useBulkCostHistory: () => ({ data: {} }) }));
const fetched = vi.hoisted(() => ({ turns: false, askQuestion: false }));
vi.mock('./hooks/useUserTurnAverages', () => ({
  useBulkTurnAverages: (_ids: string[], enabled = true) => {
    fetched.turns ||= enabled;
    return { data: {} };
  },
}));
vi.mock('./hooks/useUserAskQuestionFractions', () => ({
  useBulkAskQuestionFractions: (_ids: string[], enabled = true) => {
    fetched.askQuestion ||= enabled;
    return { data: {} };
  },
}));
vi.mock('./hooks/useUserAutomationScores', () => ({
  useBulkAutomationScores: () => ({ data: {} }),
}));

const user = {
  id: 'fixture-user',
  email: 'fixture@example.test',
  user_name: 'Fixture user',
  role: 'free',
  status: 'active',
  usage_today_usd: 1,
  usage_month_usd: 2,
  usage_alltime_usd: 3,
  usage_alltime_requests: null,
  usage_alltime_tokens: null,
} as AdminUser;

beforeEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
  fetched.turns = false;
  fetched.askQuestion = false;
  vi.mocked(listUsers).mockResolvedValue({
    total: 1,
    users: [user],
    status_counts: {
      all: 1,
      active: 1,
      pending_approval: 0,
      suspended: 0,
      rejected: 0,
      deleted: 0,
    },
    role_counts: { free: 0, pro: 0, internal: 0, admin: 0 },
    service_account_count: 0,
  });
});
afterEach(cleanup);

function renderUsers(initialConfig = buildTimeSiteConfig) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <SiteConfigProvider initialConfig={initialConfig}>
        <UsersTab />
      </SiteConfigProvider>
    </QueryClientProvider>,
  );
}

it.each([true, false])('shows the join codes panel only when enabled: %s', async (enabled) => {
  vi.mocked(getBulkUsageTotals).mockResolvedValue({ totals: {} });
  renderUsers({ ...buildTimeSiteConfig, joinCodesEnabled: enabled });
  expect(await screen.findByText('Fixture user')).toBeInTheDocument();
  expect(Boolean(screen.queryByRole('region', { name: 'Join codes' }))).toBe(enabled);
});

it('reads the list once, at the page size saved earlier', async () => {
  // Read in an effect after the first render, the saved size fetched the
  // list twice: first at the default size, then at the saved one.
  localStorage.setItem('admin.users.pageSize', '250');
  vi.mocked(getBulkUsageTotals).mockResolvedValue({ totals: {} });

  renderUsers();

  expect(await screen.findByText('Fixture user')).toBeInTheDocument();
  expect(listUsers).toHaveBeenCalledTimes(1);
  expect(listUsers).toHaveBeenCalledWith(expect.objectContaining({ limit: 250, offset: 0 }));
});

it.each([
  { hidden: ['avgTurns', 'avgUserTurns', 'askQuestion'], turns: false, askQuestion: false },
  { hidden: ['avgTurns'], turns: true, askQuestion: true },
])(
  'fetches turn and question figures only for a shown column: $hidden hidden',
  async (expected) => {
    localStorage.setItem('admin.users.hiddenColumns', JSON.stringify(expected.hidden));
    vi.mocked(getBulkUsageTotals).mockResolvedValue({ totals: {} });

    renderUsers();

    expect(await screen.findByText('Fixture user')).toBeInTheDocument();
    expect(fetched).toEqual({ turns: expected.turns, askQuestion: expected.askQuestion });
  },
);

it('shows the real table while lifetime totals are pending, then fills them in', async () => {
  let resolve!: (value: Awaited<ReturnType<typeof getBulkUsageTotals>>) => void;
  vi.mocked(getBulkUsageTotals).mockImplementation(
    () =>
      new Promise((r) => {
        resolve = r;
      }),
  );
  renderUsers();
  expect(await screen.findByText('Fixture user')).toBeInTheDocument();
  expect(screen.getByRole('table')).toBeInTheDocument();
  expect(listUsers).toHaveBeenCalledWith(expect.objectContaining({ includeUsageTotals: false }));
  expect(screen.getByTitle('All-time requests not available')).toHaveTextContent('—');
  await waitFor(() =>
    expect(getBulkUsageTotals).toHaveBeenCalledWith(['fixture-user'], expect.any(AbortSignal)),
  );
  await act(async () =>
    resolve({
      totals: {
        'fixture-user': {
          requests: 0,
          tokens: 12345,
          prompt_tokens: 12000,
          completion_tokens: 345,
          cache_read_tokens: 3000,
        },
      },
    }),
  );
  expect(await screen.findByTitle('0 requests (all-time)')).toHaveTextContent('0');
  expect(screen.getByTitle('12,345 tokens (all-time)')).toBeInTheDocument();
  expect(screen.getByTitle('12,000 input tokens (all-time)')).toHaveTextContent('12K');
  expect(screen.getByTitle('345 output tokens (all-time)')).toHaveTextContent('345');
  expect(
    screen.getByTitle('≈ 3,000 of 12,000 input tokens read from a prompt cache (all-time)'),
  ).toHaveTextContent('≈25%');
});

it('shows a dash for token sums the gateway cannot read yet', async () => {
  // While its rollup stores the days again, the sums come back null.
  vi.mocked(getBulkUsageTotals).mockResolvedValue({
    totals: {
      'fixture-user': {
        requests: 4,
        tokens: 40,
        prompt_tokens: null,
        completion_tokens: null,
        cache_read_tokens: null,
      },
    },
  });
  renderUsers();
  expect(await screen.findByTitle('4 requests (all-time)')).toBeInTheDocument();
  expect(screen.getByTitle('All-time input tokens not available')).toHaveTextContent('—');
  expect(screen.getByTitle('Cache hit ratio not available')).toHaveTextContent('—');
});

it('keeps management usable on statistics failure and retries only when asked', async () => {
  vi.mocked(getBulkUsageTotals)
    .mockRejectedValueOnce(new Error('statistics timeout'))
    .mockResolvedValueOnce({
      totals: {
        'fixture-user': {
          requests: 7,
          tokens: 8,
          prompt_tokens: null,
          completion_tokens: null,
          cache_read_tokens: null,
        },
      },
    });
  renderUsers();
  expect(await screen.findByText('Fixture user')).toBeInTheDocument();
  const retry = await screen.findByRole('button', { name: 'Retry statistics' });
  expect(getBulkUsageTotals).toHaveBeenCalledTimes(1);
  expect(screen.getByRole('table')).toBeInTheDocument();
  fireEvent.click(retry);
  expect(await screen.findByTitle('7 requests (all-time)')).toBeInTheDocument();
  expect(listUsers).toHaveBeenCalledTimes(1);
});
