import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import UsersTab from './index';
import { getBulkCostHistory, listUsers, type AdminUser } from '@/lib/api/admin';
import { chooseOption } from '@/test-utils/select';
import { daysBefore } from './lib/costHistory';

const address = vi.hoisted(() => ({ search: new URLSearchParams(), router: { replace: vi.fn() } }));
vi.mock('next/navigation', () => ({
  useSearchParams: () => address.search,
  useRouter: () => address.router,
  usePathname: () => '/dashboard/admin/users',
}));
vi.mock('@/lib/api/admin', () => ({
  listUsers: vi.fn(),
  getBulkCostHistory: vi.fn(),
  getBulkUsageTotals: vi.fn(),
  listAdminOrganizations: vi.fn(async () => []),
}));
vi.mock('./SummaryCards', () => ({
  SummaryCards: ({ activeView }: { activeView?: string | null }) => (
    <p>Card: {activeView ?? 'none'}</p>
  ),
}));
vi.mock('./UserTagsPanel', () => ({ UserTagsPanel: () => null }));
vi.mock('./JoinCodesPanel', () => ({ JoinCodesPanel: () => null }));
vi.mock('./filters/ProviderFilter', () => ({ ProviderFilter: () => null }));
vi.mock('./hooks/useUserLabels', () => ({ useBulkUserLabels: () => ({ data: {} }) }));
vi.mock('./hooks/useUserTurnAverages', () => ({ useBulkTurnAverages: () => ({ data: {} }) }));
vi.mock('./hooks/useUserAskQuestionFractions', () => ({
  useBulkAskQuestionFractions: () => ({ data: {} }),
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
  usage_today_usd: 3,
  usage_month_usd: 5,
  usage_alltime_usd: 5,
  usage_alltime_requests: 4,
  usage_alltime_tokens: 4,
} as AdminUser;

beforeEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
  address.search = new URLSearchParams();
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
    role_counts: { free: 1, pro: 0, internal: 0, admin: 0 },
    service_account_count: 0,
  });
  vi.mocked(getBulkCostHistory).mockResolvedValue({ days: 8, histories: {} });
});
afterEach(cleanup);

function renderUsers() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <UsersTab />
    </QueryClientProvider>,
  );
}

it('leaves the view when a filter changes', async () => {
  address.search = new URLSearchParams('status=pending_approval&view=pending');
  renderUsers();
  await screen.findByText('fixture@example.test');
  expect(screen.getByText('Card: pending')).toBeInTheDocument();

  chooseOption('Filter by status', 'Active');

  expect(screen.getByText('Card: none')).toBeInTheDocument();
  expect(address.router.replace).toHaveBeenLastCalledWith('/dashboard/admin/users?status=active', {
    scroll: false,
  });
});

it('leaves the view when the sort changes', async () => {
  address.search = new URLSearchParams('sort_by=cost_today&view=top-spenders-today');
  renderUsers();
  await screen.findByText('fixture@example.test');

  fireEvent.click(screen.getByRole('button', { name: 'All-time' }));

  expect(screen.getByText('Card: none')).toBeInTheDocument();
  expect(address.router.replace).toHaveBeenLastCalledWith(
    '/dashboard/admin/users?sort_by=cost_alltime',
    { scroll: false },
  );
});

it.each(['comfortable', 'compact'])(
  'marks what the Anomalies card counts in the %s view',
  async (density) => {
    localStorage.setItem('admin.users.density', density);
    const today = new Date().toISOString().slice(0, 10);
    const point = (ago: number, cost: string) => ({
      day: daysBefore(today, ago),
      cost_usd: cost,
      requests: 1,
    });
    vi.mocked(getBulkCostHistory).mockResolvedValue({
      days: 8,
      histories: {
        // The seventh day back is one of the days the rule averages over.
        'fixture-user': [point(7, '0.5'), point(6, '0.5'), point(1, '0.5'), point(0, '3')],
      },
    });
    renderUsers();

    expect(await screen.findByTitle('Anomaly: ≥5x 7d avg')).toBeInTheDocument();
    expect(getBulkCostHistory).toHaveBeenCalledWith(['fixture-user'], 8);
  },
);
