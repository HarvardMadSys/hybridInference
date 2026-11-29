// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import toast from 'react-hot-toast';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { SiteConfigProvider } from '@/components/providers/SiteConfigProvider';
import { buildTimeSiteConfig } from '@/config/site-config';
import type { OrganizationList } from '@/lib/api/adminOrganizations';
import type { MemberList, Organization, OrganizationMember } from '@/lib/api/organization';
import { PlatformOrganizationScope } from '@/lib/hooks/organizationScope';
import { APIError } from '@/lib/utils/errors';
import { chooseOption } from '@/test-utils/select';

const push = vi.fn();
vi.mock('next/navigation', () => ({
  useRouter: () => ({ push, replace: vi.fn(), prefetch: vi.fn() }),
}));
vi.mock('react-hot-toast', () => ({ default: { success: vi.fn(), error: vi.fn() } }));
vi.mock('@/components/providers', () => ({
  useAuth: () => ({ state: { user: { id: 'u-root' } } }),
}));
// The platform administrator confirms with its password here; a code or a
// fresh single sign-on is tested with the confirmation itself.
vi.mock('@/components/features/admin/confirm/adminSsoReauth', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/components/features/admin/confirm/adminSsoReauth')>()),
  useAdminSsoReauth: () => null,
  useSpendAdminSso:
    () =>
    <T,>(write: () => Promise<T>): Promise<T> =>
      write(),
}));
vi.mock('@/lib/api/organization', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api/organization')>()),
  getOrganization: vi.fn(),
  listOrganizationMembers: vi.fn(),
  setDefaultMemberLimit: vi.fn(),
}));
vi.mock('@/lib/api/adminOrganizations', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api/adminOrganizations')>()),
  listOrganizations: vi.fn(),
  attachConnection: vi.fn(),
  detachConnection: vi.fn(),
  setOrganizationRole: vi.fn(),
  setOrganizationLimit: vi.fn(),
  suspendOrganization: vi.fn(),
  restoreOrganization: vi.fn(),
  deleteOrganization: vi.fn(),
}));

import {
  attachConnection,
  deleteOrganization,
  detachConnection,
  listOrganizations,
  restoreOrganization,
  setOrganizationLimit,
  setOrganizationRole,
  suspendOrganization,
} from '@/lib/api/adminOrganizations';
import { getOrganization, listOrganizationMembers } from '@/lib/api/organization';
import { SettingsView } from '@/components/features/organization/SettingsView';

const UNIVERSITY: Organization = {
  id: 'o-1',
  name: 'Example University',
  status: 'active',
  created_at: '2026-08-28T00:00:00Z',
  member_count: 24,
  monthly_limit_usd: 1000,
  default_member_monthly_limit_usd: 20,
  spent_month_usd: 299,
  connections: [
    {
      provider_id: 'example-univ',
      available: true,
      display_name: 'Example University SSO',
      type: 'oidc',
      domains: ['example.edu'],
      enabled: true,
      auto_create: true,
      require_approval: false,
    },
  ],
  administrators: [
    { user_id: 'u-yu', email: 'yu.chen@example.edu', user_name: 'Yu Chen' },
    { user_id: 'u-jing', email: 'jing.yang@example.edu', user_name: 'Jing Yang' },
  ],
};

function member(overrides: Partial<OrganizationMember>): OrganizationMember {
  return {
    user_id: 'u-lei',
    email: 'lei.wang@example.edu',
    user_name: 'Lei Wang',
    role: 'member',
    status: 'active',
    removed: false,
    joined_at: '2026-09-01T00:00:00Z',
    requests: null,
    total_tokens: null,
    cost_usd: null,
    spent_month_usd: 0,
    monthly_limit_source: 'none',
    ...overrides,
  };
}

const MEMBERS: MemberList = {
  total: 3,
  members: [
    member({}),
    member({ user_id: 'u-yu', email: 'yu.chen@example.edu', user_name: 'Yu Chen', role: 'admin' }),
    member({
      user_id: 'u-root',
      email: 'root@platform.example.org',
      user_name: 'Root',
      protected: true,
    }),
  ],
};

const FREE: OrganizationList = {
  organizations: [],
  total: 0,
  period: null,
  totals: { organizations: 1, members: 24, requests: null, cost_usd: null },
  status_counts: { active: 1, suspended: 0 },
  available_connections: [
    { provider_id: 'example-academy', domains: ['academy.example.edu'], enabled: true },
  ],
};

let record: Organization;

function view({ platform = true }: { platform?: boolean } = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const inner = <SettingsView />;
  return render(
    <SiteConfigProvider initialConfig={buildTimeSiteConfig}>
      <QueryClientProvider client={client}>
        {platform ? <PlatformOrganizationScope id="o-1">{inner}</PlatformOrganizationScope> : inner}
      </QueryClientProvider>
    </SiteConfigProvider>,
  );
}

async function opened(button: string): Promise<HTMLElement> {
  fireEvent.click(await screen.findByRole('button', { name: button }));
  return screen.findByRole('dialog');
}

beforeEach(() => {
  record = UNIVERSITY;
  push.mockReset();
  vi.mocked(toast.success).mockReset();
  vi.mocked(getOrganization)
    .mockReset()
    .mockImplementation(async () => record);
  vi.mocked(listOrganizationMembers).mockReset().mockResolvedValue(MEMBERS);
  vi.mocked(listOrganizations).mockReset().mockResolvedValue(FREE);
  vi.mocked(attachConnection)
    .mockReset()
    .mockResolvedValue({ organization: UNIVERSITY, members_added: 2 });
  vi.mocked(detachConnection).mockReset().mockResolvedValue(UNIVERSITY);
  vi.mocked(setOrganizationRole).mockReset().mockResolvedValue(undefined);
  vi.mocked(setOrganizationLimit).mockReset().mockResolvedValue(UNIVERSITY);
  vi.mocked(suspendOrganization)
    .mockReset()
    .mockImplementation(async () => {
      record = { ...UNIVERSITY, status: 'suspended' };
      return record;
    });
  vi.mocked(restoreOrganization)
    .mockReset()
    .mockImplementation(async () => {
      record = UNIVERSITY;
      return record;
    });
  vi.mocked(deleteOrganization)
    .mockReset()
    .mockResolvedValue({
      message: 'The organization Example University was deleted.',
      accounts_suspended: 22,
      connections_disabled: ['example-univ'],
    });
});
afterEach(cleanup);

describe('the Settings page of an organization, for the platform administrator', () => {
  it('has the controls of the platform administrator; an organization administrator has none', async () => {
    const platform = view();
    await screen.findByRole('button', { name: 'Suspend organization' });
    expect(getOrganization).toHaveBeenCalledWith('/admin/organizations/o-1');
    for (const name of [
      'Delete organization',
      'Detach',
      'Attach connection',
      'Add administrator',
    ]) {
      expect(screen.getByRole('button', { name })).toBeInTheDocument();
    }
    expect(screen.getAllByRole('button', { name: 'Remove role' })).toHaveLength(2);
    expect(screen.getByLabelText('Monthly limit of the organization (USD)')).toHaveValue('1000');
    platform.unmount();

    view({ platform: false });
    await screen.findByText('Example University');
    expect(getOrganization).toHaveBeenLastCalledWith('/user/organization');
    for (const name of [
      'Suspend organization',
      'Delete organization',
      'Detach',
      'Attach connection',
      'Remove role',
      'Add administrator',
    ]) {
      expect(screen.queryByRole('button', { name })).not.toBeInTheDocument();
    }
    expect(
      screen.queryByLabelText('Monthly limit of the organization (USD)'),
    ).not.toBeInTheDocument();
  });

  it('suspends and restores the organization, each after one question', async () => {
    view();

    const suspend = await opened('Suspend organization');
    expect(suspend).toHaveAccessibleName('Suspend Example University?');
    expect(suspend).toHaveTextContent('The gateway refuses its 24 members at once');
    fireEvent.click(within(suspend).getByRole('button', { name: 'Suspend organization' }));
    await waitFor(() => expect(suspendOrganization).toHaveBeenCalledWith('o-1'));
    expect(await screen.findByRole('button', { name: 'Restore organization' })).toBeInTheDocument();
    expect(screen.getByText('Suspended')).toBeInTheDocument();

    const restore = await opened('Restore organization');
    expect(restore).toHaveAccessibleName('Restore Example University?');
    fireEvent.click(within(restore).getByRole('button', { name: 'Restore organization' }));
    await waitFor(() => expect(restoreOrganization).toHaveBeenCalledWith('o-1'));
    expect(await screen.findByRole('button', { name: 'Suspend organization' })).toBeInTheDocument();
  });

  it('deletes with the typed name, the box for the connections checked at the start, and the password', async () => {
    view();

    const dialog = await opened('Delete organization');
    expect(dialog).toHaveTextContent('This removes Example University. You cannot undo it.');
    expect(dialog).toHaveTextContent('The gateway suspends the accounts of its 24 members');
    const box = within(dialog).getByRole('checkbox', {
      name: 'Turn off the SSO connections of this organization',
    });
    expect(box).toBeChecked();
    const confirm = within(dialog).getByRole('button', { name: 'Delete organization' });
    expect(confirm).toBeDisabled();
    const typed = within(dialog).getByLabelText('Type Example University to confirm');
    fireEvent.change(typed, { target: { value: 'example university' } });
    expect(confirm).toBeDisabled();
    fireEvent.change(typed, { target: { value: 'Example University' } });
    expect(confirm).toBeEnabled();

    // Without the password the gateway is not asked.
    fireEvent.click(confirm);
    expect(
      await within(dialog).findByText('Enter your password to delete the organization.'),
    ).toBeVisible();
    expect(deleteOrganization).not.toHaveBeenCalled();

    fireEvent.change(within(dialog).getByLabelText('Your password'), {
      target: { value: 'my password' },
    });
    fireEvent.click(confirm);
    await waitFor(() =>
      expect(deleteOrganization).toHaveBeenCalledWith('o-1', {
        confirmName: 'Example University',
        disableConnections: true,
        password: 'my password',
      }),
    );
    await waitFor(() => expect(push).toHaveBeenCalledWith('/dashboard/admin/organizations'));
    expect(toast.success).toHaveBeenCalledWith(
      'Example University was deleted. 22 accounts are suspended, and 1 SSO connection is off.',
    );
  });

  it('keeps the connections on when the box is cleared, and shows a refusal of the gateway in the dialog', async () => {
    vi.mocked(deleteOrganization).mockRejectedValueOnce(
      new APIError(
        'HTTP_409',
        'You sign in through an SSO connection of this organization and have no other way to sign in. Set a password first, or keep the SSO connections on.',
        409,
        { organization_refusal: 'last_sign_in' },
      ),
    );
    view();

    const dialog = await opened('Delete organization');
    fireEvent.change(within(dialog).getByLabelText('Type Example University to confirm'), {
      target: { value: 'Example University' },
    });
    fireEvent.change(within(dialog).getByLabelText('Your password'), {
      target: { value: 'my password' },
    });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Delete organization' }));
    expect(
      await within(dialog).findByText(/You sign in through an SSO connection of this organization/),
    ).toBeVisible();
    expect(push).not.toHaveBeenCalled();

    const box = within(dialog).getByRole('checkbox', {
      name: 'Turn off the SSO connections of this organization',
    });
    fireEvent.click(box);
    expect(dialog).toHaveTextContent(
      'The entries stay on. A person who signs in through one for the first time then gets a personal account, in no organization.',
    );
    fireEvent.click(within(dialog).getByRole('button', { name: 'Delete organization' }));
    await waitFor(() =>
      expect(deleteOrganization).toHaveBeenLastCalledWith('o-1', {
        confirmName: 'Example University',
        disableConnections: false,
        password: 'my password',
      }),
    );
    await waitFor(() => expect(push).toHaveBeenCalledWith('/dashboard/admin/organizations'));
  });

  it('reads the organization again when it changed while it was deleted', async () => {
    vi.mocked(deleteOrganization).mockRejectedValueOnce(
      new APIError(
        'HTTP_409',
        'The organization got another name while it was deleted. Nothing was deleted. Read it again, then delete it.',
        409,
        { organization_refusal: 'organization_changed' },
      ),
    );
    view();
    const dialog = await opened('Delete organization');
    const reads = vi.mocked(getOrganization).mock.calls.length;
    fireEvent.change(within(dialog).getByLabelText('Type Example University to confirm'), {
      target: { value: 'Example University' },
    });
    fireEvent.change(within(dialog).getByLabelText('Your password'), {
      target: { value: 'my password' },
    });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Delete organization' }));

    expect(await within(dialog).findByText(/got another name while it was deleted/)).toBeVisible();
    await waitFor(() => expect(getOrganization).toHaveBeenCalledTimes(reads + 1));
  });

  it('attaches a free connection, and detaches one', async () => {
    view();

    const combobox = await screen.findByRole('combobox', { name: 'SSO connection to attach' });
    await waitFor(() =>
      expect(combobox).toHaveTextContent('example-academy · academy.example.edu'),
    );
    const attach = await opened('Attach connection');
    expect(attach).toHaveAccessibleName('Attach example-academy?');
    fireEvent.click(within(attach).getByRole('button', { name: 'Attach connection' }));
    await waitFor(() => expect(attachConnection).toHaveBeenCalledWith('o-1', 'example-academy'));
    await waitFor(() =>
      expect(toast.success).toHaveBeenCalledWith(
        'example-academy is attached: 2 accounts became members.',
      ),
    );

    const detach = await opened('Detach');
    expect(detach).toHaveAccessibleName('Detach Example University SSO?');
    expect(detach).toHaveTextContent('The members of Example University stay members.');
    fireEvent.click(within(detach).getByRole('button', { name: 'Detach connection' }));
    await waitFor(() => expect(detachConnection).toHaveBeenCalledWith('o-1', 'example-univ'));
  });

  it('gives the administrator role to a member with the password, and takes it back', async () => {
    view();

    // Only an active member that is no administrator, of the organization or of the platform.
    const picker = await screen.findByRole('combobox', {
      name: 'Member to give the administrator role',
    });
    await waitFor(() => expect(picker).toHaveTextContent('Lei Wang · lei.wang@example.edu'));
    expect(() => chooseOption('Member to give the administrator role', /Root/)).toThrow();
    fireEvent.keyDown(document.activeElement ?? document.body, { key: 'Escape' });

    const give = await opened('Add administrator');
    expect(give).toHaveAccessibleName(
      'Give Lei Wang the administrator role of Example University?',
    );
    fireEvent.change(within(give).getByLabelText('Your password'), {
      target: { value: 'my password' },
    });
    fireEvent.click(within(give).getByRole('button', { name: 'Add administrator' }));
    await waitFor(() =>
      expect(setOrganizationRole).toHaveBeenCalledWith('o-1', 'u-lei', 'admin', 'my password'),
    );

    fireEvent.click(screen.getAllByRole('button', { name: 'Remove role' })[0]);
    const take = await screen.findByRole('dialog');
    expect(take).toHaveAccessibleName('Take back the role of Yu Chen?');
    fireEvent.click(within(take).getByRole('button', { name: 'Remove role' }));
    await waitFor(() =>
      expect(setOrganizationRole).toHaveBeenLastCalledWith('o-1', 'u-yu', 'member', undefined),
    );
  });

  it('saves the monthly limit of the organization', async () => {
    view();

    const field = await screen.findByLabelText('Monthly limit of the organization (USD)');
    const save = within(field.closest('form') as HTMLElement).getByRole('button', { name: 'Save' });
    expect(save).toBeDisabled();
    fireEvent.change(field, { target: { value: 'a lot' } });
    fireEvent.click(save);
    expect(
      await screen.findByText('Enter an amount in USD, such as 500 or 1200.50, or leave it empty.'),
    ).toBeVisible();
    fireEvent.change(field, { target: { value: '1500' } });
    fireEvent.click(save);
    await waitFor(() =>
      expect(setOrganizationLimit).toHaveBeenCalledWith('o-1', { amount: 1500, currency: 'USD' }),
    );
  });
});

describe('the choices of the Settings page, while they are read', () => {
  it('wait for the free connections, say when they could not be read, and read them again', async () => {
    let fail: (error: Error) => void = () => {};
    vi.mocked(listOrganizations).mockImplementationOnce(
      () =>
        new Promise((_, reject) => {
          fail = reject;
        }),
    );
    view();

    const attach = await screen.findByRole('button', { name: 'Attach connection' });
    expect(attach).toBeDisabled();

    let arrive: (list: OrganizationList) => void = () => {};
    vi.mocked(listOrganizations).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          arrive = resolve;
        }),
    );
    await act(async () => fail(new Error('The gateway is not reachable.')));
    expect(
      await screen.findByText('The SSO connections that can be attached could not be read.'),
    ).toBeVisible();
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(await screen.findByRole('button', { name: 'Loading...' })).toHaveAttribute(
      'aria-disabled',
      'true',
    );
    await act(async () => arrive(FREE));
    expect(await screen.findByRole('button', { name: 'Attach connection' })).toBeEnabled();
  });

  it('wait for the members, say when they could not be read, and read them again', async () => {
    vi.mocked(listOrganizationMembers).mockRejectedValueOnce(
      new Error('The gateway is not reachable.'),
    );
    view();

    expect(
      await screen.findByText('The members could not be read, so no administrator can be added.'),
    ).toBeVisible();
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(await screen.findByRole('button', { name: 'Add administrator' })).toBeEnabled();
    expect(listOrganizationMembers).toHaveBeenLastCalledWith(
      { status: 'active', sortBy: 'name', order: 'asc', limit: 500 },
      '/admin/organizations/o-1',
    );
  });
});
