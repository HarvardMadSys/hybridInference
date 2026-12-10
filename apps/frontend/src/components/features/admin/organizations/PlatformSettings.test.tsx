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
import { openOptions } from '@/test-utils/select';

const push = vi.fn();
vi.mock('next/navigation', () => ({
  useRouter: () => ({ push, replace: vi.fn(), prefetch: vi.fn() }),
}));
vi.mock('react-hot-toast', () => ({ default: { success: vi.fn(), error: vi.fn() } }));
vi.mock('@/components/providers', () => ({
  useAuth: () => ({ state: { user: { id: 'u-root' } } }),
}));
// The platform administrator confirms with its password, unless a test gives it
// a fresh single sign-on at its identity provider instead.
const adminSso = vi.hoisted(() => ({ current: null as null | Record<string, unknown> }));
vi.mock('@/components/features/admin/confirm/adminSsoReauth', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/components/features/admin/confirm/adminSsoReauth')>()),
  useAdminSsoReauth: () => adminSso.current,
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
    protected: false,
    spent_today_usd: 0,
    spent_7d_usd: 0,
    spent_alltime_usd: 0,
    spend_days: [],
    ...overrides,
  };
}

const MEMBERS: MemberList = {
  total: 3,
  members: [
    member({}),
    member({
      user_id: 'u-yu',
      email: 'yu.chen@example.edu',
      user_name: 'Yu Chen',
      role: 'admin',
      protected: true,
    }),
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
  adminSso.current = null;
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
      'Detach Example University SSO',
      'Attach connection',
      'Add administrator',
      'Remove role of Yu Chen',
      'Remove role of Jing Yang',
    ]) {
      expect(screen.getByRole('button', { name })).toBeInTheDocument();
    }
    expect(screen.getByLabelText('Monthly limit of the organization (USD)')).toHaveValue('1000');
    platform.unmount();

    view({ platform: false });
    await screen.findByText('Example University');
    expect(getOrganization).toHaveBeenLastCalledWith('/user/organization');
    for (const name of [
      'Suspend organization',
      'Delete organization',
      'Detach Example University SSO',
      'Attach connection',
      'Remove role of Yu Chen',
      'Add administrator',
    ]) {
      expect(screen.queryByRole('button', { name })).not.toBeInTheDocument();
    }
    expect(screen.queryByRole('searchbox', { name: 'Find a member' })).not.toBeInTheDocument();
    expect(
      screen.queryByLabelText('Monthly limit of the organization (USD)'),
    ).not.toBeInTheDocument();
  });

  it('suspends and restores the organization, each after one question', async () => {
    view();

    const suspend = await opened('Suspend organization');
    expect(suspend).toHaveAccessibleName('Suspend Example University?');
    expect(suspend).toHaveTextContent(
      'The gateway refuses its 24 members: their sign-ins, their sessions and their API keys. It does not refuse a platform administrator.',
    );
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

  it('deletes with the typed name and the password, and always switches the connections off', async () => {
    view();

    const dialog = await opened('Delete organization');
    expect(dialog).toHaveTextContent('This removes Example University. You cannot undo it.');
    expect(dialog).toHaveTextContent(
      'The gateway suspends the accounts of its 24 members: the sessions end and the API keys are revoked. It does not suspend a platform administrator, or an account that waits for approval.',
    );
    // The connections are switched off, as the gateway does by default: the dialog says so,
    // and offers no choice.
    expect(dialog).toHaveTextContent(
      'Its SSO connections are switched off in SSO_PROVIDERS and belong to no organization, so nobody signs in through them. Admin → Settings can switch them on again.',
    );
    expect(within(dialog).queryByRole('checkbox')).not.toBeInTheDocument();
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

  it('says how to delete when the delete would switch off the only way the administrator signs in', async () => {
    // Only an administrator that signs in through single sign-on alone can get this refusal:
    // it confirms at its identity provider, not with a password.
    adminSso.current = {
      provider: { id: 'example-univ', name: 'Example University SSO' },
      purpose: 'admin_action',
      confirmed: true,
      draft: null,
      settle: vi.fn(),
      returnTo: '/dashboard/admin/organizations/o-1/settings',
      userId: 'u-root',
    };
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
    expect(within(dialog).queryByLabelText('Your password')).not.toBeInTheDocument();
    fireEvent.change(within(dialog).getByLabelText('Type Example University to confirm'), {
      target: { value: 'Example University' },
    });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Delete organization' }));

    // The gateway's sentence offers to keep the connections on, which the dialog does not.
    expect(
      await within(dialog).findByText(
        'You sign in only through an SSO connection of this organization, and the delete switches it off. Set a password for your account first, then delete the organization.',
      ),
    ).toBeVisible();
    expect(deleteOrganization).toHaveBeenCalledWith('o-1', {
      confirmName: 'Example University',
      disableConnections: true,
    });
    expect(push).not.toHaveBeenCalled();
  });

  it('says to correct SSO_PROVIDERS first when the gateway cannot switch its entries off', async () => {
    vi.mocked(deleteOrganization).mockRejectedValueOnce(
      new APIError(
        'HTTP_409',
        'SSO_PROVIDERS is not valid, so its entries cannot be switched off. Correct it in Admin Settings first, or keep the SSO connections on.',
        409,
        { organization_refusal: 'settings_invalid' },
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
      await within(dialog).findByText(
        'SSO_PROVIDERS is not valid, so the delete cannot switch its entries off. Correct it in Admin → Settings first, then delete the organization.',
      ),
    ).toBeVisible();
    expect(push).not.toHaveBeenCalled();
  });

  it.each(['organization_changed', 'confirm_name_mismatch'])(
    'reads the organization again after a refusal %s',
    async (code) => {
      vi.mocked(deleteOrganization).mockRejectedValueOnce(
        new APIError('HTTP_409', 'The organization changed. Nothing was deleted.', 409, {
          organization_refusal: code,
        }),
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

      // The dialog keeps the name it was opened with: it says to open it again.
      expect(
        await within(dialog).findByText(
          'The organization changed. Nothing was deleted. Close this dialog and open it again: the page now reads the organization as it is.',
        ),
      ).toBeVisible();
      await waitFor(() => expect(getOrganization).toHaveBeenCalledTimes(reads + 1));
    },
  );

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

    const detach = await opened('Detach Example University SSO');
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
    expect(
      within(openOptions(picker))
        .getAllByRole('option')
        .map((option) => option.textContent),
    ).toEqual(['Lei Wang · lei.wang@example.edu']);
    fireEvent.keyDown(picker, { key: 'Escape' });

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

    fireEvent.click(screen.getByRole('button', { name: 'Remove role of Yu Chen' }));
    const take = await screen.findByRole('dialog');
    expect(take).toHaveAccessibleName('Take back the role of Yu Chen?');
    fireEvent.click(within(take).getByRole('button', { name: 'Remove role' }));
    await waitFor(() =>
      expect(setOrganizationRole).toHaveBeenLastCalledWith('o-1', 'u-yu', 'member', undefined),
    );
  });

  it('takes a limit of an organization above the highest limit of a member', async () => {
    view();
    const field = await screen.findByLabelText('Monthly limit of the organization (USD)');
    fireEvent.change(field, { target: { value: '2000000' } });
    fireEvent.click(
      within(field.closest('form') as HTMLElement).getByRole('button', { name: 'Save' }),
    );
    await waitFor(() =>
      expect(setOrganizationLimit).toHaveBeenCalledWith('o-1', {
        amount: 2000000,
        currency: 'USD',
      }),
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
    // The search stays: its text can be changed, or the read tried again.
    expect(screen.getByRole('searchbox', { name: 'Find a member' })).toBeEnabled();
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(await screen.findByRole('button', { name: 'Add administrator' })).toBeEnabled();
    expect(listOrganizationMembers).toHaveBeenLastCalledWith(
      { status: 'active', sortBy: 'name', order: 'asc', limit: 50 },
      '/admin/organizations/o-1',
    );
  });

  it('send to the search when the first members by name are all administrators', async () => {
    vi.mocked(listOrganizationMembers).mockResolvedValue({
      total: 120,
      members: [MEMBERS.members[1], MEMBERS.members[2]],
    });
    view();

    expect(
      await screen.findByText(
        'The first 50 members by name are administrators already. Find the others with the search.',
      ),
    ).toBeVisible();
    expect(screen.getByRole('button', { name: 'Add administrator' })).toBeDisabled();
  });

  it('say nothing of a search while it is read, and then what it found', async () => {
    let found: (list: MemberList) => void = () => {};
    vi.mocked(listOrganizationMembers).mockImplementation((query) =>
      query.search
        ? new Promise((resolve) => {
            found = resolve;
          })
        : Promise.resolve({ total: 120, members: [MEMBERS.members[1], MEMBERS.members[2]] }),
    );
    view();
    const hint = await screen.findByText(
      'The first 50 members by name are administrators already. Find the others with the search.',
    );

    fireEvent.change(screen.getByRole('searchbox', { name: 'Find a member' }), {
      target: { value: 'zoe' },
    });
    // While the search is read, the hint does not speak of it.
    await waitFor(() => expect(hint).toBeEmptyDOMElement());
    expect(
      screen.queryByText('No active member that is not an administrator matches this search.'),
    ).not.toBeInTheDocument();

    await act(async () =>
      found({
        total: 1,
        members: [
          member({ user_id: 'u-zoe', email: 'zoe.zhou@example.edu', user_name: 'Zoe Zhou' }),
        ],
      }),
    );
    await waitFor(() =>
      expect(
        screen.getByRole('combobox', { name: 'Member to give the administrator role' }),
      ).toHaveTextContent('Zoe Zhou · zoe.zhou@example.edu'),
    );
  });

  it('find a member to give the role on the gateway, beyond the first members by name', async () => {
    vi.mocked(listOrganizationMembers).mockImplementation(async (query) =>
      query.search
        ? {
            total: 1,
            members: [
              member({ user_id: 'u-zoe', email: 'zoe.zhou@example.edu', user_name: 'Zoe Zhou' }),
            ],
          }
        : { total: 120, members: MEMBERS.members },
    );
    view();

    const hint = await screen.findByText(
      'The first 50 members by name. Find the others with the search.',
    );
    // Said to a screen reader too: a live region that the choice points to.
    expect(hint).toHaveAttribute('role', 'status');
    expect(
      screen.getByRole('combobox', { name: 'Member to give the administrator role' }),
    ).toHaveAccessibleDescription('The first 50 members by name. Find the others with the search.');
    fireEvent.change(screen.getByRole('searchbox', { name: 'Find a member' }), {
      target: { value: ' zoe ' },
    });
    const picker = screen.getByRole('combobox', { name: 'Member to give the administrator role' });
    await waitFor(() => expect(picker).toHaveTextContent('Zoe Zhou · zoe.zhou@example.edu'));
    expect(listOrganizationMembers).toHaveBeenLastCalledWith(
      { status: 'active', search: 'zoe', sortBy: 'name', order: 'asc', limit: 50 },
      '/admin/organizations/o-1',
    );

    vi.mocked(listOrganizationMembers).mockResolvedValue({ total: 0, members: [] });
    fireEvent.change(screen.getByRole('searchbox', { name: 'Find a member' }), {
      target: { value: 'nobody' },
    });
    expect(
      await screen.findByText('No active member that is not an administrator matches this search.'),
    ).toBeVisible();
    expect(screen.getByRole('button', { name: 'Add administrator' })).toBeDisabled();
  });
});
