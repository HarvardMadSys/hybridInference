// @vitest-environment jsdom
import { chooseOption } from '@/test-utils/select';
import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import toast from 'react-hot-toast';
import { APIError } from '@/lib/utils/errors';
import UsersTab from './index';
import { USERS_SUMMARY_QUERY_KEY } from './hooks/useUsersSummary';
import {
  approveUser,
  batchApproveUsers,
  getUserDetail,
  listModelVisibility,
  listUsers,
  rejectUser,
  updateUser,
  type AdminUser,
  type UserDetail,
} from '@/lib/api/admin';

vi.mock('react-hot-toast', () => ({ default: { success: vi.fn(), error: vi.fn() } }));

/** The administrator's single sign-on confirmation; none unless a test sets one. */
const adminSso = vi.hoisted(() => ({
  current: null as null | {
    provider: { id: string; name: string };
    purpose: 'admin_action';
    confirmed: boolean;
    draft: string | null;
    settle: (error?: unknown) => void;
    returnTo: string;
    userId: string;
  },
}));
vi.mock('@/components/features/admin/confirm/adminSsoReauth', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/components/features/admin/confirm/adminSsoReauth')>()),
  useAdminSsoReauth: () => adminSso.current,
  useSpendAdminSso:
    () =>
    async <T,>(write: () => Promise<T>): Promise<T> => {
      try {
        const result = await write();
        adminSso.current?.settle();
        return result;
      } catch (error) {
        adminSso.current?.settle(error);
        throw error;
      }
    },
}));

/** Back from the provider, confirmed: the next guarded action needs no password. */
function confirmedSso() {
  const settle = vi.fn();
  adminSso.current = {
    provider: { id: 'okta', name: 'Okta' },
    purpose: 'admin_action',
    confirmed: true,
    draft: null,
    settle,
    returnTo: '/dashboard/admin/users',
    userId: 'u-admin',
  };
  return settle;
}
vi.mock('next/navigation', () => {
  const search = new URLSearchParams();
  const router = { replace: vi.fn() };
  return {
    useSearchParams: () => search,
    useRouter: () => router,
    usePathname: () => '/dashboard/admin/users',
  };
});
// Tag editing needs its own client and has its own tests.
vi.mock('./UserTagsSection', () => ({ UserTagsSection: () => null }));
vi.mock('@/lib/api/admin', () => ({
  listUsers: vi.fn(),
  getBulkUsageTotals: vi.fn(),
  listAdminOrganizations: vi.fn(async () => []),
  getUserDetail: vi.fn(),
  // The projects panel loads on its own; these tests are about the rest.
  getUserProjects: vi.fn(() => new Promise(() => {})),
  getUserPortraitHistory: vi.fn(() => new Promise(() => {})),
  getUserPortraitDays: vi.fn(() => new Promise(() => {})),
  getUserPortraitMonth: vi.fn(() => new Promise(() => {})),
  writeUserPortraitMonth: vi.fn(),
  listModelVisibility: vi.fn(),
  updateUser: vi.fn(),
  approveUser: vi.fn(),
  batchApproveUsers: vi.fn(),
  rejectUser: vi.fn(),
  deleteUser: vi.fn(),
  resumeUser: vi.fn(),
  hardDeleteUser: vi.fn(),
}));
vi.mock('./SummaryCards', () => ({ SummaryCards: () => null }));
vi.mock('./UserTagsPanel', () => ({ UserTagsPanel: () => null }));
vi.mock('./SavedViews', () => ({ SavedViews: () => null }));
vi.mock('./FilterBar', () => ({ FilterBar: () => null }));
vi.mock('./hooks/useUserCostHistory', () => ({ useBulkCostHistory: () => ({ data: {} }) }));
vi.mock('./hooks/useUserTurnAverages', () => ({ useBulkTurnAverages: () => ({ data: {} }) }));
vi.mock('./hooks/useUserAskQuestionFractions', () => ({
  useBulkAskQuestionFractions: () => ({ data: {} }),
}));
vi.mock('./hooks/useUserAutomationScores', () => ({
  useBulkAutomationScores: () => ({ data: {} }),
}));

function listedUser(status: string): AdminUser {
  return {
    id: 'fixture-user',
    email: 'fixture@example.test',
    user_name: 'Fixture user',
    role: 'free',
    status,
    usage_today_usd: 0,
    usage_month_usd: 0,
    usage_alltime_usd: 0,
    usage_alltime_requests: 0,
    usage_alltime_tokens: 0,
  } as AdminUser;
}

function detail(overrides: Partial<UserDetail> = {}): UserDetail {
  return {
    id: 'fixture-user',
    email: 'fixture@example.test',
    user_name: 'Fixture user',
    role: 'free',
    status: 'active',
    email_verified: true,
    created_at: '2024-01-01T00:00:00Z',
    last_login_at: null,
    has_key: true,
    key_prefix: 'hyi_123',
    quota_daily_usd: 100,
    quota_monthly_usd: null,
    usage_today_usd: 0,
    usage_today_requests: 0,
    usage_month_usd: 0,
    usage_month_requests: 0,
    models_used: [],
    disabled_models: [],
    last_request_at: null,
    max_concurrent_requests: null,
    admin_note: null,
    suspension_message: null,
    avg_turns: null,
    avg_user_turns: null,
    ask_question_fraction: null,
    organization: null,
    two_factor_enabled: false,
    sso_identities: [],
    tag_memberships: [],
    tag_limits: {
      quota_daily_cost: null,
      quota_monthly_cost: null,
      max_concurrent_requests: null,
      allowed_models: null,
      currency: 'USD',
    },
    ...overrides,
  };
}

function mockList(status: string) {
  vi.mocked(listUsers).mockResolvedValue({
    total: 1,
    users: [listedUser(status)],
    status_counts: {
      all: 1,
      active: status === 'active' ? 1 : 0,
      pending_approval: status === 'pending_approval' ? 1 : 0,
      suspended: 0,
      rejected: 0,
      deleted: 0,
    },
    role_counts: { free: 0, pro: 0, internal: 0, admin: 0 },
    service_account_count: 0,
  });
}

beforeEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
  vi.mocked(listModelVisibility).mockResolvedValue({ models: [], applications: [] });
});
afterEach(cleanup);

function renderUsers(client = new QueryClient({ defaultOptions: { queries: { retry: false } } })) {
  return render(
    <QueryClientProvider client={client}>
      <UsersTab />
    </QueryClientProvider>,
  );
}

it('sends exactly one PATCH for an account-settings save', async () => {
  mockList('active');
  vi.mocked(getUserDetail)
    .mockResolvedValueOnce(detail({ role: 'pro' }))
    .mockResolvedValueOnce(detail({ role: 'free' }));
  vi.mocked(updateUser).mockResolvedValue({
    user_id: 'fixture-user',
    updated_fields: ['role'],
    message: 'ok',
  });
  renderUsers();

  fireEvent.click(await screen.findByText('fixture@example.test'));
  await screen.findByRole('combobox', { name: 'Role' });
  chooseOption('Role', 'Free');
  expect(updateUser).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button', { name: 'Save changes to account settings' }));

  // A lower role is the administrator's to set: nothing to confirm.
  expect(screen.queryByRole('dialog')).toBeNull();
  await waitFor(() => expect(toast.success).toHaveBeenCalledWith('Saved'));
  await waitFor(() =>
    expect(screen.queryByRole('button', { name: 'Save changes to account settings' })).toBeNull(),
  );
  expect(vi.mocked(updateUser).mock.calls).toEqual([['fixture-user', { role: 'free' }]]);
});

it('asks for the password before it raises a role, and sends it with the one PATCH', async () => {
  mockList('active');
  vi.mocked(getUserDetail)
    .mockResolvedValueOnce(detail())
    .mockResolvedValueOnce(detail({ role: 'admin' }));
  vi.mocked(updateUser)
    .mockRejectedValueOnce(new Error('Current password is incorrect.'))
    .mockResolvedValueOnce({ user_id: 'fixture-user', updated_fields: ['role'], message: 'ok' });
  renderUsers();

  fireEvent.click(await screen.findByText('fixture@example.test'));
  await screen.findByRole('combobox', { name: 'Role' });
  chooseOption('Role', 'Admin');
  fireEvent.click(screen.getByRole('button', { name: 'Save changes to account settings' }));

  const dialog = await screen.findByRole('dialog');
  expect(dialog).toHaveTextContent('Give fixture@example.test the admin role?');
  fireEvent.click(within(dialog).getByRole('button', { name: 'Save changes' }));
  expect(await within(dialog).findByRole('alert')).toHaveTextContent(
    'Enter your password to raise this role.',
  );
  expect(updateUser).not.toHaveBeenCalled();

  fireEvent.change(within(dialog).getByLabelText('Your password'), {
    target: { value: 'wrong' },
  });
  fireEvent.click(within(dialog).getByRole('button', { name: 'Save changes' }));
  // A refusal keeps the dialog open, with the reason, for another try.
  expect(await within(dialog).findByRole('alert')).toHaveTextContent(
    'Current password is incorrect.',
  );

  fireEvent.change(within(dialog).getByLabelText('Your password'), {
    target: { value: 'right' },
  });
  fireEvent.click(within(dialog).getByRole('button', { name: 'Save changes' }));
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  expect(vi.mocked(updateUser).mock.calls).toEqual([
    ['fixture-user', { role: 'admin', password: 'wrong' }],
    ['fixture-user', { role: 'admin', password: 'right' }],
  ]);
});

it('approves on the click and toasts a failure, then approves on the next click', async () => {
  mockList('pending_approval');
  vi.mocked(approveUser)
    .mockRejectedValueOnce(new Error('User is not pending approval'))
    .mockResolvedValueOnce({
      user_id: 'fixture-user',
      email: 'fixture@example.test',
      status: 'active',
      message: 'ok',
    });
  renderUsers();

  fireEvent.click(await screen.findByRole('button', { name: 'Approve' }));
  expect(screen.queryByRole('dialog')).toBeNull();
  await waitFor(() => expect(toast.error).toHaveBeenCalledWith('User is not pending approval'));
  expect(toast.success).not.toHaveBeenCalled();

  fireEvent.click(screen.getByRole('button', { name: 'Approve' }));
  await waitFor(() => expect(toast.success).toHaveBeenCalledWith('Approved fixture@example.test'));
  expect(approveUser).toHaveBeenCalledTimes(2);
  expect(approveUser).toHaveBeenLastCalledWith('fixture-user');
  expect(toast.error).toHaveBeenCalledTimes(1);
});

it('reads the summary cards again after a write, as it does the list', async () => {
  mockList('pending_approval');
  vi.mocked(approveUser).mockResolvedValue({
    user_id: 'fixture-user',
    email: 'fixture@example.test',
    status: 'active',
    message: 'ok',
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const summaryKey = [...USERS_SUMMARY_QUERY_KEY, 'USD'];
  client.setQueryData(summaryKey, {});
  renderUsers(client);

  const approve = await screen.findByRole('button', { name: 'Approve' });
  expect(client.getQueryState(summaryKey)?.isInvalidated).toBe(false);
  fireEvent.click(approve);
  await waitFor(() => expect(client.getQueryState(summaryKey)?.isInvalidated).toBe(true));
});

it('shows a failed rejection inside its confirmation instead of a toast', async () => {
  mockList('pending_approval');
  vi.mocked(rejectUser)
    .mockRejectedValueOnce(new Error('User is not pending approval'))
    .mockResolvedValueOnce({
      user_id: 'fixture-user',
      email: 'fixture@example.test',
      status: 'rejected',
      message: 'ok',
    });
  renderUsers();

  fireEvent.click(await screen.findByRole('button', { name: 'Reject' }));
  const dialog = screen.getByRole('dialog', { name: 'Reject fixture@example.test?' });
  fireEvent.change(within(dialog).getByLabelText('Reason for rejection (required)'), {
    target: { value: 'not a student' },
  });
  fireEvent.click(within(dialog).getByRole('button', { name: 'Reject' }));

  expect(await within(dialog).findByRole('alert')).toHaveTextContent(
    'User is not pending approval',
  );
  expect(toast.error).not.toHaveBeenCalled();
  expect(toast.success).not.toHaveBeenCalled();

  fireEvent.click(within(dialog).getByRole('button', { name: 'Reject' }));
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  expect(rejectUser).toHaveBeenCalledTimes(2);
  expect(rejectUser).toHaveBeenLastCalledWith('fixture-user', 'not a student');
  expect(toast.success).toHaveBeenCalledWith('Rejected fixture@example.test');
});

function mockPendingList(...ids: string[]) {
  vi.mocked(listUsers).mockResolvedValue({
    total: ids.length,
    users: ids.map((id) => ({
      ...listedUser('pending_approval'),
      id,
      email: `${id}@example.test`,
    })),
    status_counts: {
      all: ids.length,
      active: 0,
      pending_approval: ids.length,
      suspended: 0,
      rejected: 0,
      deleted: 0,
    },
    role_counts: { free: 0, pro: 0, internal: 0, admin: 0 },
    service_account_count: 0,
  });
}

it('approves the selected users in one request and names the ones left out', async () => {
  mockPendingList('ann', 'bob', 'cat');
  vi.mocked(batchApproveUsers).mockResolvedValue({
    approved: [
      { user_id: 'ann', email: 'ann@example.test' },
      { user_id: 'cat', email: 'cat@example.test' },
    ],
    skipped: [{ user_id: 'bob', reason: 'not_pending', status: 'active' }],
    message: 'Approved 2 users. 1 not approved: no longer pending or not found.',
  });
  renderUsers();

  fireEvent.click(
    await screen.findByRole('checkbox', { name: 'Select all pending users on this page' }),
  );
  fireEvent.click(screen.getByRole('button', { name: 'Approve selected' }));
  const dialog = screen.getByRole('dialog', { name: 'Approve 3 users?' });
  fireEvent.click(within(dialog).getByRole('button', { name: 'Approve 3' }));

  await waitFor(() => expect(toast.success).toHaveBeenCalledWith('Approved 2 users'));
  expect(toast.error).toHaveBeenCalledWith('Not approved, no longer pending: bob@example.test');
  expect(vi.mocked(batchApproveUsers).mock.calls).toEqual([[['ann', 'bob', 'cat']]]);
  expect(approveUser).not.toHaveBeenCalled();
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
});

it('says in the confirmation when none of the selected users could be approved', async () => {
  mockPendingList('ann');
  vi.mocked(batchApproveUsers).mockResolvedValue({
    approved: [],
    skipped: [{ user_id: 'ann', reason: 'not_pending', status: 'rejected' }],
    message: 'Approved 0 users. 1 not approved: no longer pending or not found.',
  });
  renderUsers();

  fireEvent.click(await screen.findByRole('checkbox', { name: 'Select ann@example.test' }));
  fireEvent.click(screen.getByRole('button', { name: 'Approve selected' }));
  const dialog = screen.getByRole('dialog', { name: 'Approve ann@example.test?' });
  fireEvent.click(within(dialog).getByRole('button', { name: 'Approve' }));

  expect(await within(dialog).findByRole('alert')).toHaveTextContent(
    'None of the selected users was approved: ann@example.test is no longer pending.',
  );
  expect(toast.success).not.toHaveBeenCalled();
  expect(toast.error).not.toHaveBeenCalled();
});

it('spends a single sign-on confirmation on a raised role, so the next one asks again', async () => {
  const settle = confirmedSso();
  mockList('active');
  vi.mocked(getUserDetail)
    .mockResolvedValueOnce(detail())
    .mockResolvedValueOnce(detail({ role: 'admin' }));
  vi.mocked(updateUser).mockResolvedValueOnce({
    user_id: 'fixture-user',
    updated_fields: ['role'],
    message: 'ok',
  });
  renderUsers();

  fireEvent.click(await screen.findByText('fixture@example.test'));
  await screen.findByRole('combobox', { name: 'Role' });
  chooseOption('Role', 'Admin');
  fireEvent.click(screen.getByRole('button', { name: 'Save changes to account settings' }));
  const dialog = await screen.findByRole('dialog');
  expect(within(dialog).queryByLabelText('Your password')).not.toBeInTheDocument();
  fireEvent.click(within(dialog).getByRole('button', { name: 'Save changes' }));

  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  expect(vi.mocked(updateUser).mock.calls).toEqual([['fixture-user', { role: 'admin' }]]);
  expect(settle).toHaveBeenCalledWith();
  adminSso.current = null;
});

it('asks for the password before it takes the admin role away, and sends it', async () => {
  mockList('active');
  vi.mocked(getUserDetail)
    .mockResolvedValueOnce(detail({ role: 'admin' }))
    .mockResolvedValueOnce(detail({ role: 'pro' }));
  vi.mocked(updateUser).mockResolvedValueOnce({
    user_id: 'fixture-user',
    updated_fields: ['role'],
    message: 'ok',
  });
  renderUsers();

  fireEvent.click(await screen.findByText('fixture@example.test'));
  await screen.findByRole('combobox', { name: 'Role' });
  chooseOption('Role', 'Pro');
  fireEvent.click(screen.getByRole('button', { name: 'Save changes to account settings' }));

  const dialog = await screen.findByRole('dialog');
  expect(dialog).toHaveTextContent('Take the admin role from fixture@example.test?');
  fireEvent.click(within(dialog).getByRole('button', { name: 'Save changes' }));
  expect(await within(dialog).findByRole('alert')).toHaveTextContent(
    'Enter your password to take the admin role away.',
  );
  expect(updateUser).not.toHaveBeenCalled();

  fireEvent.change(within(dialog).getByLabelText('Your password'), {
    target: { value: 'right' },
  });
  fireEvent.click(within(dialog).getByRole('button', { name: 'Save changes' }));
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  expect(vi.mocked(updateUser).mock.calls).toEqual([
    ['fixture-user', { role: 'pro', password: 'right' }],
  ]);
});

it('approves an administrator only once confirmed, with the password', async () => {
  vi.mocked(listUsers).mockResolvedValue({
    total: 1,
    users: [{ ...listedUser('pending_approval'), role: 'admin' }],
    status_counts: {
      all: 1,
      active: 0,
      pending_approval: 1,
      suspended: 0,
      rejected: 0,
      deleted: 0,
    },
    role_counts: { free: 0, pro: 0, internal: 0, admin: 0 },
    service_account_count: 0,
  });
  vi.mocked(approveUser).mockResolvedValue({
    user_id: 'fixture-user',
    email: 'fixture@example.test',
    status: 'active',
    message: 'ok',
  });
  renderUsers();

  fireEvent.click(await screen.findByRole('button', { name: 'Approve' }));
  const dialog = screen.getByRole('dialog', {
    name: 'Approve the administrator fixture@example.test?',
  });
  fireEvent.change(within(dialog).getByLabelText('Your password'), {
    target: { value: 'right' },
  });
  fireEvent.click(within(dialog).getByRole('button', { name: 'Approve' }));

  await waitFor(() => expect(toast.success).toHaveBeenCalledWith('Approved fixture@example.test'));
  expect(vi.mocked(approveUser).mock.calls).toEqual([['fixture-user', undefined, 'right']]);
});

it('names an account a batch approval left to be approved on its own', async () => {
  mockPendingList('ann', 'bob');
  vi.mocked(batchApproveUsers).mockResolvedValue({
    approved: [{ user_id: 'ann', email: 'ann@example.test' }],
    skipped: [{ user_id: 'bob', reason: 'needs_confirmation', status: 'pending_approval' }],
    message:
      'Approved 1 user. 1 not approved: an account approved with a role above free is approved on its own, which asks you to confirm.',
  });
  renderUsers();

  fireEvent.click(
    await screen.findByRole('checkbox', { name: 'Select all pending users on this page' }),
  );
  fireEvent.click(screen.getByRole('button', { name: 'Approve selected' }));
  const dialog = screen.getByRole('dialog', { name: 'Approve 2 users?' });
  fireEvent.click(within(dialog).getByRole('button', { name: 'Approve 2' }));

  await waitFor(() => expect(toast.success).toHaveBeenCalledWith('Approved ann@example.test'));
  expect(toast.error).toHaveBeenCalledWith(
    'Not approved, needs your confirmation: approve bob@example.test on its own',
  );
});

it('says in the confirmation when no user selected could be approved in a batch', async () => {
  mockPendingList('ann', 'bob', 'cy');
  vi.mocked(batchApproveUsers).mockResolvedValue({
    approved: [],
    skipped: [
      { user_id: 'ann', reason: 'needs_confirmation', status: 'pending_approval' },
      { user_id: 'bob', reason: 'not_pending', status: 'active' },
      { user_id: 'cy', reason: 'needs_confirmation', status: 'pending_approval' },
    ],
    message:
      'Approved 0 users. 1 left unchanged: not found or no longer pending. 2 not approved: an account approved with a role above free is approved on its own, which asks you to confirm.',
  });
  renderUsers();

  fireEvent.click(
    await screen.findByRole('checkbox', { name: 'Select all pending users on this page' }),
  );
  fireEvent.click(screen.getByRole('button', { name: 'Approve selected' }));
  const dialog = screen.getByRole('dialog', { name: 'Approve 3 users?' });
  fireEvent.click(within(dialog).getByRole('button', { name: 'Approve 3' }));

  expect(await within(dialog).findByRole('alert')).toHaveTextContent(
    'None of the selected users was approved: bob@example.test is no longer pending; approve ann@example.test, cy@example.test one at a time, which asks you to confirm.',
  );
});

it('says in the confirmation when the only user selected is approved on its own', async () => {
  mockPendingList('ann');
  vi.mocked(batchApproveUsers).mockResolvedValue({
    approved: [],
    skipped: [{ user_id: 'ann', reason: 'needs_confirmation', status: 'pending_approval' }],
    message:
      'Approved 0 users. 1 not approved: an account approved with a role above free is approved on its own, which asks you to confirm.',
  });
  renderUsers();

  fireEvent.click(await screen.findByRole('checkbox', { name: 'Select ann@example.test' }));
  fireEvent.click(screen.getByRole('button', { name: 'Approve selected' }));
  const dialog = screen.getByRole('dialog', { name: 'Approve ann@example.test?' });
  fireEvent.click(within(dialog).getByRole('button', { name: 'Approve' }));

  expect(await within(dialog).findByRole('alert')).toHaveTextContent(
    'None of the selected users was approved: approve ann@example.test on its own, which asks you to confirm.',
  );
});

it('approves an account with the internal role only once confirmed, with the password', async () => {
  vi.mocked(listUsers).mockResolvedValue({
    total: 1,
    users: [{ ...listedUser('pending_approval'), role: 'internal' }],
    status_counts: {
      all: 1,
      active: 0,
      pending_approval: 1,
      suspended: 0,
      rejected: 0,
      deleted: 0,
    },
    role_counts: { free: 0, pro: 0, internal: 0, admin: 0 },
    service_account_count: 0,
  });
  vi.mocked(approveUser).mockResolvedValue({
    user_id: 'fixture-user',
    email: 'fixture@example.test',
    status: 'active',
    message: 'ok',
  });
  renderUsers();

  fireEvent.click(await screen.findByRole('button', { name: 'Approve' }));
  const dialog = screen.getByRole('dialog', {
    name: 'Approve fixture@example.test with the internal role?',
  });
  expect(approveUser).not.toHaveBeenCalled();
  fireEvent.change(within(dialog).getByLabelText('Your password'), {
    target: { value: 'right' },
  });
  fireEvent.click(within(dialog).getByRole('button', { name: 'Approve' }));

  await waitFor(() => expect(toast.success).toHaveBeenCalledWith('Approved fixture@example.test'));
  expect(vi.mocked(approveUser).mock.calls).toEqual([['fixture-user', undefined, 'right']]);
});

it('asks when the gateway asks to confirm an approval, and approves with the password', async () => {
  // The list shows the account free; the gateway approves it as an
  // administrator (its address is in ADMIN_EMAILS), so it asks.
  mockList('pending_approval');
  const asked =
    'Approving fixture@example.test as an administrator (ADMIN_EMAILS) needs your confirmation: ' +
    'your password, or the code or single sign-on your account confirms with.';
  vi.mocked(approveUser)
    .mockRejectedValueOnce(new APIError('ADMIN_CONFIRMATION_REQUIRED', asked, 403))
    .mockResolvedValueOnce({
      user_id: 'fixture-user',
      email: 'fixture@example.test',
      status: 'active',
      message: 'ok',
    });
  renderUsers();

  fireEvent.click(await screen.findByRole('button', { name: 'Approve' }));
  const dialog = await screen.findByRole('dialog', { name: 'Approve fixture@example.test?' });
  expect(dialog).toHaveTextContent(asked);
  expect(toast.error).not.toHaveBeenCalled();
  fireEvent.change(within(dialog).getByLabelText('Your password'), {
    target: { value: 'right' },
  });
  fireEvent.click(within(dialog).getByRole('button', { name: 'Approve' }));

  await waitFor(() => expect(toast.success).toHaveBeenCalledWith('Approved fixture@example.test'));
  expect(vi.mocked(approveUser).mock.calls).toEqual([
    ['fixture-user'],
    ['fixture-user', undefined, 'right'],
  ]);
  expect(toast.error).not.toHaveBeenCalled();
});

it('rejects a pending administrator only with the password', async () => {
  vi.mocked(listUsers).mockResolvedValue({
    total: 1,
    users: [{ ...listedUser('pending_approval'), role: 'admin' }],
    status_counts: {
      all: 1,
      active: 0,
      pending_approval: 1,
      suspended: 0,
      rejected: 0,
      deleted: 0,
    },
    role_counts: { free: 0, pro: 0, internal: 0, admin: 0 },
    service_account_count: 0,
  });
  vi.mocked(rejectUser).mockResolvedValue({
    user_id: 'fixture-user',
    email: 'fixture@example.test',
    status: 'rejected',
    message: 'ok',
  });
  renderUsers();

  fireEvent.click(await screen.findByRole('button', { name: 'Reject' }));
  const dialog = screen.getByRole('dialog', { name: 'Reject fixture@example.test?' });
  expect(dialog).toHaveTextContent('a rejected account is never approved');
  fireEvent.change(within(dialog).getByLabelText('Reason for rejection (required)'), {
    target: { value: 'not on the team' },
  });
  fireEvent.click(within(dialog).getByRole('button', { name: 'Reject' }));
  expect(await within(dialog).findByRole('alert')).toHaveTextContent(
    'Enter your password to confirm.',
  );
  expect(rejectUser).not.toHaveBeenCalled();

  fireEvent.change(within(dialog).getByLabelText('Your password'), {
    target: { value: 'right' },
  });
  fireEvent.click(within(dialog).getByRole('button', { name: 'Reject' }));
  await waitFor(() => expect(toast.success).toHaveBeenCalledWith('Rejected fixture@example.test'));
  expect(vi.mocked(rejectUser).mock.calls).toEqual([['fixture-user', 'not on the team', 'right']]);
});
