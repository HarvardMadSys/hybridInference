// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { SiteConfigProvider } from '@/components/providers/SiteConfigProvider';
import { buildTimeSiteConfig } from '@/config/site-config';
import type {
  OrganizationList,
  OrganizationListItem,
  OrganizationListQuery,
} from '@/lib/api/adminOrganizations';
import { chooseOption } from '@/test-utils/select';

const push = vi.fn();
vi.mock('next/navigation', () => ({
  useRouter: () => ({ push, replace: vi.fn(), prefetch: vi.fn() }),
}));
vi.mock('react-hot-toast', () => ({ default: { success: vi.fn(), error: vi.fn() } }));
vi.mock('@/lib/api/adminOrganizations', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api/adminOrganizations')>()),
  listOrganizations: vi.fn(),
  createOrganization: vi.fn(),
}));

import { createOrganization, listOrganizations } from '@/lib/api/adminOrganizations';
import { OrganizationsAdmin } from './OrganizationsAdmin';

function organization(overrides: Partial<OrganizationListItem>): OrganizationListItem {
  return {
    id: 'o-1',
    name: 'Example University',
    status: 'active',
    created_at: '2026-08-28T00:00:00Z',
    member_count: 24,
    monthly_limit_usd: 1000,
    spent_month_usd: 299,
    connections: [],
    administrators: [],
    domains: ['example.edu'],
    requests: 4471,
    cost_usd: 122,
    spend_share: 0.18,
    ...overrides,
  };
}

const INSTITUTE = organization({
  id: 'o-2',
  name: 'Example Institute of Technology',
  member_count: 58,
  monthly_limit_usd: 2500,
  spent_month_usd: 756,
  domains: ['institute.example.edu'],
  requests: 11214,
  cost_usd: 317.59,
  spend_share: 0.46,
});
const COLLEGE = organization({
  id: 'o-3',
  name: 'Example College',
  status: 'suspended',
  member_count: 16,
  monthly_limit_usd: 170,
  spent_month_usd: 150,
  domains: ['college.example.edu'],
  requests: 725,
  cost_usd: 23.42,
  spend_share: 0.03,
});

function list(
  organizations: OrganizationListItem[],
  overrides: Partial<OrganizationList> = {},
): OrganizationList {
  return {
    organizations,
    total: organizations.length,
    period: '7d',
    totals: { organizations: 5, members: 145, requests: 24570, cost_usd: 692.11 },
    status_counts: { active: 4, suspended: 1 },
    available_connections: [
      { provider_id: 'example-academy', domains: ['academy.example.edu'], enabled: true },
      { provider_id: 'example-lab', domains: ['lab.example.org'], enabled: false },
    ],
    ...overrides,
  };
}

function view() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <SiteConfigProvider initialConfig={buildTimeSiteConfig}>
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    </SiteConfigProvider>
  );
  return render(<OrganizationsAdmin />, { wrapper });
}

/** The last query the list was asked for. */
function lastQuery(): OrganizationListQuery {
  return vi.mocked(listOrganizations).mock.lastCall?.[0] as OrganizationListQuery;
}

function row(name: string): HTMLElement {
  return screen.getByRole('link', { name }).closest('tr') as HTMLElement;
}

beforeEach(() => {
  push.mockReset();
  vi.mocked(listOrganizations)
    .mockReset()
    .mockResolvedValue(list([INSTITUTE, organization({}), COLLEGE]));
  vi.mocked(createOrganization).mockReset();
});
afterEach(cleanup);

describe('the Organizations tab', () => {
  it('shows the totals, the count of each status and a row for each organization', async () => {
    view();

    await screen.findByRole('link', { name: 'Example University' });
    expect(screen.getByText('Organizations', { selector: 'p' }).parentElement).toHaveTextContent(
      '5',
    );
    expect(screen.getByText('Members', { selector: 'p' }).parentElement).toHaveTextContent('145');
    expect(screen.getByText('Spend', { selector: 'p' }).parentElement).toHaveTextContent('$692.11');
    expect(screen.getByText('Requests', { selector: 'p' }).parentElement).toHaveTextContent(
      '24,570',
    );
    const status = screen.getByRole('group', { name: 'Status' });
    expect(within(status).getByRole('button', { name: 'All 5' })).toHaveAttribute(
      'aria-pressed',
      'true',
    );
    expect(within(status).getByRole('button', { name: 'Active 4' })).toBeInTheDocument();
    expect(within(status).getByRole('button', { name: 'Suspended 1' })).toBeInTheDocument();

    const institute = row('Example Institute of Technology');
    expect(institute).toHaveTextContent('institute.example.edu');
    expect(institute).toHaveTextContent('Active');
    expect(institute).toHaveTextContent('58');
    expect(institute).toHaveTextContent('11,214');
    expect(institute).toHaveTextContent('$317.59');
    expect(institute).toHaveTextContent('46%');
    expect(institute).toHaveTextContent('$756 / $2,500');
    const college = row('Example College');
    expect(college).toHaveTextContent('Suspended');
    // $150 of $170 is near the limit: the figure says so.
    expect(within(college).getByTitle('Near the limit')).toBeInTheDocument();
    // The list is asked for a period, by the spend, largest first.
    expect(lastQuery()).toMatchObject({
      period: '7d',
      status: 'all',
      sortBy: 'spend',
      order: 'desc',
    });
  });

  it('asks for another period, a status, a search and an order', async () => {
    view();
    await screen.findByRole('link', { name: 'Example University' });

    fireEvent.click(screen.getByRole('button', { name: /30 days/i }));
    await waitFor(() => expect(lastQuery()).toMatchObject({ period: '30d' }));

    fireEvent.click(screen.getByRole('button', { name: 'Suspended 1' }));
    await waitFor(() => expect(lastQuery()).toMatchObject({ status: 'suspended' }));

    fireEvent.change(screen.getByRole('searchbox', { name: 'Search organizations' }), {
      target: { value: ' college ' },
    });
    await waitFor(() => expect(lastQuery()).toMatchObject({ search: 'college' }));

    fireEvent.click(screen.getByRole('button', { name: 'Members' }));
    await waitFor(() => expect(lastQuery()).toMatchObject({ sortBy: 'members', order: 'desc' }));
    fireEvent.click(screen.getByRole('button', { name: /Members/ }));
    await waitFor(() => expect(lastQuery()).toMatchObject({ sortBy: 'members', order: 'asc' }));
    fireEvent.click(screen.getByRole('button', { name: 'Organization' }));
    await waitFor(() => expect(lastQuery()).toMatchObject({ sortBy: 'name', order: 'asc' }));
  });

  it('opens an organization from its row', async () => {
    view();

    const link = await screen.findByRole('link', { name: 'Example College' });
    expect(link).toHaveAttribute('href', '/dashboard/admin/organizations/o-3/overview');
    fireEvent.click(row('Example College').children[3] as HTMLElement);
    expect(push).toHaveBeenCalledWith('/dashboard/admin/organizations/o-3/overview');
  });

  it('says when no organization matches, and clears the filters', async () => {
    view();
    await screen.findByRole('link', { name: 'Example University' });
    vi.mocked(listOrganizations).mockResolvedValue(list([], { total: 0 }));

    fireEvent.change(screen.getByRole('searchbox', { name: 'Search organizations' }), {
      target: { value: 'nothing' },
    });
    await screen.findByText('No organization matches.');
    vi.mocked(listOrganizations).mockResolvedValue(list([INSTITUTE]));
    fireEvent.click(screen.getByRole('button', { name: 'Clear filters' }));

    // The first page of the whole list, as it was read before the search.
    await screen.findByRole('link', { name: 'Example Institute of Technology' });
    expect(screen.getByRole('link', { name: 'Example College' })).toBeInTheDocument();
    expect(screen.getByRole('searchbox', { name: 'Search organizations' })).toHaveValue('');
    expect(screen.getByRole('button', { name: 'All 5' })).toHaveAttribute('aria-pressed', 'true');
  });

  it('says that a deployment has no organization yet', async () => {
    vi.mocked(listOrganizations).mockResolvedValue(
      list([], { total: 0, status_counts: { active: 0, suspended: 0 } }),
    );
    view();

    expect(await screen.findByText('No organization yet.')).toBeInTheDocument();
  });

  it('says when the list could not be read, and reads it again', async () => {
    vi.mocked(listOrganizations).mockRejectedValueOnce(new Error('The gateway is not reachable.'));
    view();

    expect(await screen.findByText('The organizations could not be read.')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(await screen.findByRole('link', { name: 'Example University' })).toBeInTheDocument();
  });
});

describe('a new organization', () => {
  it('is made from a name, a connection and a limit, and appears in the list', async () => {
    const academy = organization({
      id: 'o-9',
      name: 'Example Academy',
      domains: ['academy.example.edu'],
      requests: 0,
      cost_usd: 0,
      spend_share: 0,
    });
    vi.mocked(createOrganization).mockResolvedValue({
      organization: academy,
      members_added: 3,
    });
    view();
    await screen.findByRole('link', { name: 'Example University' });

    fireEvent.click(screen.getByRole('button', { name: 'New organization' }));
    const dialog = await screen.findByRole('dialog', { name: 'New organization' });
    fireEvent.change(within(dialog).getByLabelText('Name'), {
      target: { value: '  Example Academy ' },
    });
    // The first free connection is chosen; one that is switched off says so.
    expect(within(dialog).getByRole('combobox', { name: 'SSO connection' })).toHaveTextContent(
      'example-academy · academy.example.edu',
    );
    chooseOption('SSO connection', 'example-lab · lab.example.org (turned off)', dialog);
    chooseOption('SSO connection', 'example-academy · academy.example.edu', dialog);
    fireEvent.change(within(dialog).getByLabelText('Monthly limit (USD)'), {
      target: { value: '500' },
    });
    vi.mocked(listOrganizations).mockResolvedValue(list([INSTITUTE, academy]));
    fireEvent.click(within(dialog).getByRole('button', { name: 'Create organization' }));

    await waitFor(() =>
      expect(createOrganization).toHaveBeenCalledWith({
        name: 'Example Academy',
        providerIds: ['example-academy'],
        limit: { amount: 500, currency: 'USD' },
      }),
    );
    expect(await screen.findByRole('link', { name: 'Example Academy' })).toBeInTheDocument();
    expect(screen.queryByRole('dialog', { name: 'New organization' })).not.toBeInTheDocument();
  });

  it('keeps the dialog open with the reason when the gateway refuses it', async () => {
    vi.mocked(createOrganization).mockRejectedValue(
      new Error('The SSO connection example-academy belongs to another organization.'),
    );
    view();
    await screen.findByRole('link', { name: 'Example University' });

    fireEvent.click(screen.getByRole('button', { name: 'New organization' }));
    const dialog = await screen.findByRole('dialog', { name: 'New organization' });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Create organization' }));
    expect(await within(dialog).findByText('Enter the name of the organization.')).toBeVisible();
    expect(createOrganization).not.toHaveBeenCalled();

    fireEvent.change(within(dialog).getByLabelText('Name'), {
      target: { value: 'Example Academy' },
    });
    fireEvent.change(within(dialog).getByLabelText('Monthly limit (USD)'), {
      target: { value: 'a lot' },
    });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Create organization' }));
    expect(
      await within(dialog).findByText(
        'Enter an amount in USD, such as 500 or 1200.50, or leave it empty.',
      ),
    ).toBeVisible();

    fireEvent.change(within(dialog).getByLabelText('Monthly limit (USD)'), {
      target: { value: '' },
    });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Create organization' }));
    expect(
      await within(dialog).findByText(
        'The SSO connection example-academy belongs to another organization.',
      ),
    ).toBeVisible();
    expect(createOrganization).toHaveBeenCalledWith({
      name: 'Example Academy',
      providerIds: ['example-academy'],
      limit: { amount: null, currency: 'USD' },
    });
  });

  it('waits for the connections, says when they could not be read, and reads them again', async () => {
    let fail: (error: Error) => void = () => {};
    vi.mocked(listOrganizations).mockImplementationOnce(
      () =>
        new Promise((_, reject) => {
          fail = reject;
        }),
    );
    view();

    fireEvent.click(screen.getByRole('button', { name: 'New organization' }));
    const dialog = await screen.findByRole('dialog', { name: 'New organization' });
    // While the list is read, nothing can be made.
    expect(within(dialog).getByRole('button', { name: 'Create organization' })).toBeDisabled();

    let retry: (value: OrganizationList) => void = () => {};
    vi.mocked(listOrganizations).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          retry = resolve;
        }),
    );
    await act(async () => fail(new Error('The gateway is not reachable.')));
    expect(
      await within(dialog).findByText(
        'The SSO connections could not be read, so no organization can be made.',
      ),
    ).toBeVisible();
    expect(within(dialog).getByRole('button', { name: 'Create organization' })).toBeDisabled();

    fireEvent.click(within(dialog).getByRole('button', { name: 'Retry' }));
    // The retry says that it runs.
    expect(await within(dialog).findByRole('button', { name: 'Loading...' })).toHaveAttribute(
      'aria-disabled',
      'true',
    );
    await act(async () => retry(list([INSTITUTE])));
    await waitFor(() =>
      expect(within(dialog).getByRole('button', { name: 'Create organization' })).toBeEnabled(),
    );
  });

  it('says that no connection is free', async () => {
    vi.mocked(listOrganizations).mockResolvedValue(
      list([INSTITUTE], { available_connections: [] }),
    );
    view();
    await screen.findByRole('link', { name: 'Example Institute of Technology' });

    fireEvent.click(screen.getByRole('button', { name: 'New organization' }));
    const dialog = await screen.findByRole('dialog', { name: 'New organization' });
    expect(
      within(dialog).getByText(/Each SSO_PROVIDERS entry belongs to an organization/),
    ).toBeVisible();
    expect(within(dialog).getByRole('button', { name: 'Create organization' })).toBeDisabled();
  });
});
