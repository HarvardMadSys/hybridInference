// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { SiteConfigProvider } from '@/components/providers/SiteConfigProvider';
import { buildTimeSiteConfig } from '@/config/site-config';
import type { Organization } from '@/lib/api/organization';
import { APIError } from '@/lib/utils/errors';

const route = vi.hoisted(() => ({ id: 'o-1', page: 'overview' }));
vi.mock('next/navigation', () => ({
  useParams: () => ({ id: route.id }),
  usePathname: () => `/dashboard/admin/organizations/${route.id}/${route.page}`,
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), prefetch: vi.fn() }),
}));
// The frame of the Admin console (second factor, single sign-on return) is
// tested with the Admin layout; here it only places the header and the tabs.
vi.mock('@/components/features/admin/AdminFrame', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/components/features/admin/AdminFrame')>()),
  AdminFrame: ({
    header,
    nav,
    children,
  }: {
    header: ReactNode;
    nav: ReactNode;
    children: ReactNode;
  }) => (
    <div>
      {header}
      {nav}
      <main>{children}</main>
    </div>
  ),
}));
const gate = vi.hoisted(() => ({ passed: true }));
vi.mock('@/components/features/twoFactor/AdminTwoFactorGate', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/components/features/twoFactor/AdminTwoFactorGate')>()),
  useAdminTwoFactorPassed: () => gate.passed,
}));
vi.mock('@/lib/api/organization', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api/organization')>()),
  getOrganization: vi.fn(),
}));

import { getOrganization } from '@/lib/api/organization';
import { useOrganization } from '@/lib/hooks/queries/useOrganization';
import PlatformOrganizationLayout from './layout';

const RECORDS: Record<string, Organization> = {
  '/admin/organizations/o-1': {
    id: 'o-1',
    name: 'Example University',
    status: 'active',
    created_at: '2026-08-28T00:00:00Z',
    member_count: 24,
    spent_month_usd: 299,
    connections: [],
    administrators: [],
  },
  '/admin/organizations/o-2': {
    id: 'o-2',
    name: 'Example College',
    status: 'suspended',
    created_at: '2026-09-01T00:00:00Z',
    member_count: 16,
    spent_month_usd: 150,
    connections: [],
    administrators: [],
  },
};

/** What a page below the layout reads of its organization. */
function Page() {
  const { data } = useOrganization();
  return <p>page of {data?.name ?? 'nothing yet'}</p>;
}

let client: QueryClient;
function view(page: ReactNode = <Page />) {
  const wrapper = ({ children }: { children: ReactNode }) => (
    <SiteConfigProvider initialConfig={buildTimeSiteConfig}>
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    </SiteConfigProvider>
  );
  return render(<PlatformOrganizationLayout>{page}</PlatformOrganizationLayout>, { wrapper });
}

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  route.id = 'o-1';
  route.page = 'overview';
  gate.passed = true;
  vi.mocked(getOrganization)
    .mockReset()
    .mockImplementation(async (root) => {
      const record = RECORDS[root as string];
      if (!record) throw new APIError('HTTP_404', 'No such organization.', 404);
      return record;
    });
});
afterEach(cleanup);

describe('the pages of one organization, for the platform administrator', () => {
  it('name the organization of the path, its status, and who reads', async () => {
    view();

    expect(await screen.findByRole('heading', { name: 'Example University' })).toBeInTheDocument();
    const header = screen.getByRole('banner');
    expect(within(header).getByText('Active')).toBeInTheDocument();
    expect(within(header).getByText('Platform administrator view')).toBeInTheDocument();
    expect(within(header).getByRole('link', { name: 'Organizations' })).toHaveAttribute(
      'href',
      '/dashboard/admin/organizations',
    );
    expect(await screen.findByText('page of Example University')).toBeInTheDocument();
    expect(getOrganization).toHaveBeenCalledWith('/admin/organizations/o-1');
  });

  it('link each tab below the organization of the path', async () => {
    view();

    const tabs = await screen.findByRole('navigation', { name: 'Organization sections' });
    expect(
      within(tabs)
        .getAllByRole('link')
        .map((link) => link.getAttribute('href')),
    ).toEqual([
      '/dashboard/admin/organizations/o-1/overview',
      '/dashboard/admin/organizations/o-1/members',
      '/dashboard/admin/organizations/o-1/usage',
      '/dashboard/admin/organizations/o-1/audit-log',
      '/dashboard/admin/organizations/o-1/settings',
    ]);
    expect(within(tabs).getByRole('link', { name: 'Overview' })).toHaveAttribute(
      'aria-current',
      'page',
    );
  });

  it('show nothing of an organization that was opened before', async () => {
    const first = view();
    await screen.findByText('page of Example University');
    first.unmount();

    // The second organization is read slowly: until it arrives, nothing of the first one shows.
    let arrive: (record: Organization) => void = () => {};
    vi.mocked(getOrganization).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          arrive = resolve;
        }),
    );
    route.id = 'o-2';
    view();

    expect(await screen.findByRole('heading', { name: 'o-2' })).toBeInTheDocument();
    expect(screen.getByText('page of nothing yet')).toBeInTheDocument();
    expect(screen.queryByText(/Example University/)).not.toBeInTheDocument();

    arrive(RECORDS['/admin/organizations/o-2']);
    expect(await screen.findByRole('heading', { name: 'Example College' })).toBeInTheDocument();
    expect(screen.getByText('page of Example College')).toBeInTheDocument();
  });

  it('say on each page that a suspended organization is refused', async () => {
    route.id = 'o-2';
    view();

    expect(await screen.findByRole('status')).toHaveTextContent(
      'This organization is suspended. The gateway refuses the sign-ins, the sessions and the API keys of its members, except a platform administrator. Restore it on the Settings page.',
    );
    expect(within(screen.getByRole('banner')).getByText('Suspended')).toBeInTheDocument();
  });

  it('read nothing while the second factor of the administrator is owed', async () => {
    gate.passed = false;
    // The pages are below the gate in the Admin frame; here only the header could read.
    view(<p>a page</p>);

    expect(await screen.findByRole('heading', { name: 'o-1' })).toBeInTheDocument();
    expect(getOrganization).not.toHaveBeenCalled();
  });

  it('say when the organization could not be read, and read it again', async () => {
    vi.mocked(getOrganization).mockRejectedValueOnce(
      new APIError('HTTP_500', 'The gateway is not reachable.', 500),
    );
    view();

    expect(
      await screen.findByText(
        'The organization could not be read, so its name and status are not shown.',
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'o-1' })).toBeInTheDocument();
    fireEvent.click(screen.getAllByRole('button', { name: 'Retry' })[0]);
    expect(await screen.findByRole('heading', { name: 'Example University' })).toBeInTheDocument();
  });

  it('say that an unknown organization does not exist, with the way back', async () => {
    route.id = 'o-gone';
    view();

    expect(
      await screen.findByText('No organization has this id. It may have been deleted.'),
    ).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Organization not found' })).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'All organizations' })).toHaveAttribute(
      'href',
      '/dashboard/admin/organizations',
    );
    expect(
      screen.queryByRole('navigation', { name: 'Organization sections' }),
    ).not.toBeInTheDocument();
  });
});
