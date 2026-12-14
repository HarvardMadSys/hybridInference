// @vitest-environment jsdom
import { chooseOption } from '@/test-utils/select';
import '@testing-library/jest-dom/vitest';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import toast from 'react-hot-toast';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { SiteConfigProvider } from '@/components/providers/SiteConfigProvider';
import { buildTimeSiteConfig } from '@/config/site-config';
import { APIError } from '@/lib/utils/errors';
import { UserTable } from './UserTable';
import type { UserRow } from './types';

const cnyConfig = { ...buildTimeSiteConfig, accounting: { currency: 'CNY' as const } };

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
// Tag editing needs its own client and has its own tests.
vi.mock('./UserTagsSection', () => ({ UserTagsSection: () => null }));
vi.mock('@/lib/api/admin', () => ({
  getUserDetail: vi.fn(),
  // The projects panel loads on its own; these tests are about the rest.
  getUserProjects: vi.fn(() => new Promise(() => {})),
  getUserPortraitHistory: vi.fn(() => new Promise(() => {})),
  getUserPortraitDays: vi.fn(() => new Promise(() => {})),
  getUserPortraitMonth: vi.fn(() => new Promise(() => {})),
  writeUserPortraitMonth: vi.fn(),
  listModelVisibility: vi.fn(),
  removeUserPhone: vi.fn(),
  resetUserTwoFactor: vi.fn(),
  rotateServiceAccountKey: vi.fn(),
  updateUser: vi.fn(),
}));

import {
  getUserDetail,
  listModelVisibility,
  removeUserPhone,
  resetUserTwoFactor,
  rotateServiceAccountKey,
  updateUser as apiUpdateUser,
} from '@/lib/api/admin';
import type { UpdateUserData, UserDetail } from '@/lib/api/admin';

const baseUser: UserRow = {
  id: 'user-1',
  email: 'user@example.com',
  user_name: 'User',
  role: 'free',
  status: 'active',
  email_verified: true,
  approval_note: null,
  reviewed_at: null,
  reviewed_by: null,
  signup_reason: null,
  admin_note: null,
  created_at: '2024-01-01T00:00:00Z',
  last_login_at: null,
  has_key: true,
  key_prefix: 'hyi_123',
  key_status: 'active',
  usage_today_usd: '0',
  usage_month_usd: '0',
  usage_alltime_usd: '0',
  usage_alltime_requests: 0,
  usage_alltime_tokens: 0,
  is_service_account: false,
  usage_alltime_prompt_tokens: 0,
  usage_alltime_completion_tokens: 0,
  usage_alltime_cache_read_tokens: 0,
  organization: null,
  tags: [],
};

function tableProps(
  user: UserRow = baseUser,
  overrides: Partial<Parameters<typeof UserTable>[0]> = {},
): Parameters<typeof UserTable>[0] {
  return {
    users: [user],
    costHistories: {},
    turnAverages: {},
    askQuestionFractions: {},
    automationScores: {},
    scoreState: 'idle',
    scoreSortDir: null,
    onScoreHeader: vi.fn(),
    density: 'comfortable',
    filterState: {
      status: null,
      search: '',
      sortBy: 'created',
      minCostToday: null,
      minCostMonth: null,
      quotaState: null,
      provider: null,
      activeWithinHours: null,
      anomaly: null,
      tag: null,
      role: null,
      view: null,
    },
    onSortChange: vi.fn(),
    onApprove: vi.fn(async () => undefined),
    onApproveMany: vi.fn(async () => undefined),
    onReject: vi.fn(async () => undefined),
    onUpdate: vi.fn(async () => undefined),
    onSuspend: vi.fn(async () => undefined),
    onResume: vi.fn(async () => undefined),
    onDelete: vi.fn(async () => undefined),
    onHardDelete: vi.fn(async () => undefined),
    ...overrides,
  };
}

function renderTable(
  user: UserRow = baseUser,
  overrides: Partial<Parameters<typeof UserTable>[0]> = {},
) {
  return render(<UserTable {...tableProps(user, overrides)} />);
}

function dialog() {
  return screen.getByRole('dialog');
}

function clickInDialog(name: string | RegExp) {
  fireEvent.click(within(dialog()).getByRole('button', { name }));
}

async function expand(label = 'user@example.com') {
  fireEvent.click(screen.getByText(label));
  await screen.findByRole('textbox', { name: 'Admin note' });
}

describe('UserTable disabled models editing', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  afterEach(() => {
    cleanup();
  });

  it('renders disabled models from user detail and saves selection changes', async () => {
    vi.mocked(getUserDetail)
      .mockResolvedValueOnce({
        id: 'user-1',
        email: 'user@example.com',
        user_name: 'User',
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
        models_used: ['gpt-4o-mini'],
        disabled_models: ['claude-3-5-sonnet'],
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
      })
      .mockResolvedValueOnce({
        id: 'user-1',
        email: 'user@example.com',
        user_name: 'User',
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
        models_used: ['gpt-4o-mini'],
        disabled_models: ['claude-3-5-sonnet', 'gpt-4o-mini'],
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
      });
    vi.mocked(listModelVisibility).mockResolvedValue({
      models: [
        {
          model_id: 'claude-3-5-sonnet',
          baseline_required_role: 'free',
          override_required_role: null,
          effective_required_role: 'free',
          reserved_for: [],
        },
        {
          model_id: 'gpt-4o-mini',
          baseline_required_role: 'free',
          override_required_role: null,
          effective_required_role: 'free',
          reserved_for: [],
        },
      ],
      applications: [],
    });
    vi.mocked(apiUpdateUser).mockResolvedValue({
      user_id: 'user-1',
      updated_fields: ['disabled_models'],
      message: 'ok',
    });

    const onUpdate = vi.fn(async () => undefined);
    renderTable(baseUser, { onUpdate });

    fireEvent.click(screen.getByText('user@example.com'));

    // Editable in place: the checkboxes show the saved denylist, with no Edit
    // step and no save bar until something changes.
    const modelAccess = await screen.findByTestId('disabled-models-panel');
    expect(screen.getByText('Model access')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^Edit / })).toBeNull();
    expect(within(modelAccess).getByLabelText('Enable claude-3-5-sonnet')).not.toBeChecked();
    expect(within(modelAccess).getByLabelText('Disable gpt-4o-mini')).toBeChecked();
    expect(screen.queryByRole('button', { name: 'Save changes to account settings' })).toBeNull();

    fireEvent.click(within(modelAccess).getByLabelText('Disable gpt-4o-mini'));
    expect(screen.getByText('1 unsaved change')).toBeVisible();
    expect(onUpdate).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Save changes to account settings' }));

    // Save writes at once: no confirmation.
    expect(screen.queryByRole('dialog')).toBeNull();
    await waitFor(() =>
      expect(screen.queryByRole('button', { name: 'Save changes to account settings' })).toBeNull(),
    );
    expect(onUpdate).toHaveBeenCalledTimes(1);
    expect(onUpdate).toHaveBeenCalledWith('user-1', {
      disabled_models: ['claude-3-5-sonnet', 'gpt-4o-mini'],
    });
    // The panel shows the refetched, saved values, with no drafts left.
    expect(within(modelAccess).getByLabelText('Enable claude-3-5-sonnet')).not.toBeChecked();
    expect(within(modelAccess).getByLabelText('Enable gpt-4o-mini')).not.toBeChecked();
    expect(screen.queryByRole('button', { name: 'Save changes to account settings' })).toBeNull();
    // The table writes only through onUpdate, never a second direct PATCH.
    expect(apiUpdateUser).not.toHaveBeenCalled();
  });

  it('renders models above the user role as role-locked and does not toggle them', async () => {
    const proUser: UserRow = { ...baseUser, role: 'pro' };
    vi.mocked(getUserDetail).mockResolvedValue({
      id: 'user-1',
      email: 'user@example.com',
      user_name: 'User',
      role: 'pro',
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
    });
    vi.mocked(listModelVisibility).mockResolvedValue({
      models: [
        {
          model_id: 'deepseek-v4-flash',
          baseline_required_role: 'internal',
          override_required_role: null,
          effective_required_role: 'internal',
          reserved_for: [],
        },
        {
          model_id: 'gpt-4o-mini',
          baseline_required_role: 'free',
          override_required_role: null,
          effective_required_role: 'free',
          reserved_for: [],
        },
      ],
      applications: [],
    });

    const onUpdate = vi.fn(async () => undefined);
    renderTable(proUser, { onUpdate });

    fireEvent.click(screen.getByText('user@example.com'));

    const modelAccess = await screen.findByTestId('disabled-models-panel');
    expect(screen.getByText('Model access')).toBeInTheDocument();

    // Role-locked model: disabled checkbox, requires-internal badge.
    const lockedCheckbox = within(modelAccess).getByLabelText(
      'deepseek-v4-flash requires internal role',
    );
    expect(lockedCheckbox).toBeDisabled();
    expect(lockedCheckbox).not.toBeChecked();
    expect(within(modelAccess).getByText('requires internal')).toBeInTheDocument();

    // Reachable model still togglable.
    expect(within(modelAccess).getByLabelText('Disable gpt-4o-mini')).toBeChecked();

    // Clicking the locked checkbox is a no-op: it must not add the model to the
    // denylist. With no other change there is nothing to save, so no save bar.
    fireEvent.click(lockedCheckbox);
    expect(screen.queryByRole('button', { name: 'Save changes to account settings' })).toBeNull();

    // Toggle a reachable model afterward to force a save call we can inspect,
    // proving the locked model never entered the denylist.
    fireEvent.click(within(modelAccess).getByLabelText('Disable gpt-4o-mini'));
    expect(screen.getByText('1 unsaved change')).toBeVisible();
    fireEvent.click(screen.getByRole('button', { name: 'Save changes to account settings' }));

    await waitFor(() => {
      expect(onUpdate).toHaveBeenCalled();
    });
    expect(onUpdate).toHaveBeenCalledWith('user-1', { disabled_models: ['gpt-4o-mini'] });
    for (const call of onUpdate.mock.calls as unknown as Array<[string, Record<string, unknown>]>) {
      const patch = call[1] as { disabled_models?: string[] };
      expect(patch.disabled_models ?? []).not.toContain('deepseek-v4-flash');
    }
  });

  it('shows the signup reason for a pending user when expanded', async () => {
    const pendingUser: UserRow = {
      ...baseUser,
      status: 'pending_approval',
      has_key: false,
      signup_reason: 'Building a course assistant for CS50.',
    };
    vi.mocked(getUserDetail).mockResolvedValue({
      id: 'user-1',
      email: 'user@example.com',
      user_name: 'User',
      role: 'free',
      status: 'pending_approval',
      email_verified: true,
      created_at: '2024-01-01T00:00:00Z',
      last_login_at: null,
      has_key: false,
      key_prefix: null,
      quota_daily_usd: null,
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
    });
    vi.mocked(listModelVisibility).mockResolvedValue({ models: [], applications: [] });

    renderTable(pendingUser);

    fireEvent.click(screen.getByText('user@example.com'));

    expect(await screen.findByText('Signup reason')).toBeInTheDocument();
    expect(screen.getByText('Building a course assistant for CS50.')).toBeInTheDocument();
  });
});

function detailFixture(overrides: Partial<UserDetail> = {}): UserDetail {
  return {
    id: 'user-1',
    email: 'user@example.com',
    user_name: 'User',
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

describe('UserTable portrait labels', () => {
  afterEach(cleanup);

  const userLabels = {
    'user-1': {
      day: '2026-12-03',
      labels: ['graduate student', 'agentic coding', 'compilers', 'night owl', 'python'],
    },
  };

  it('shows the first labels on their own line in the comfortable view, counting the rest', () => {
    renderTable(baseUser, { userLabels, density: 'comfortable' });
    const line = screen.getByLabelText('Labels');
    expect(within(line).getByText('graduate student')).toBeVisible();
    expect(within(line).getByText('compilers')).toBeVisible();
    expect(within(line).queryByText('night owl')).toBeNull();
    expect(within(line).getByText('+2')).toHaveAttribute('title', 'night owl, python');
  });

  it('shows no labels in the compact view', () => {
    renderTable(baseUser, { userLabels, density: 'compact' });
    expect(screen.queryByLabelText('Labels')).toBeNull();
    expect(screen.queryByText('graduate student')).toBeNull();
  });

  it('shows tags in both views, and labels on a line of their own in the comfortable one', () => {
    const tagged = { ...baseUser, tags: ['unattended'] };
    renderTable(tagged, { userLabels, density: 'compact' });
    expect(screen.getByText('unattended')).toBeVisible();
    cleanup();
    renderTable(tagged, { userLabels, density: 'comfortable' });
    expect(screen.getByText('unattended')).toBeVisible();
    expect(within(screen.getByLabelText('Labels')).queryByText('unattended')).toBeNull();
  });
});

describe('UserTable service accounts', () => {
  afterEach(cleanup);

  const service: UserRow = {
    ...baseUser,
    email: null,
    login_name: 'usage-insight',
    user_name: 'Usage Insights',
    role: 'internal',
    is_service_account: true,
  };

  it.each(['compact', 'comfortable'] as const)('shows the Name in the %s view', (density) => {
    renderTable(service, { density });
    expect(screen.getByText('usage-insight')).toBeVisible();
    expect(screen.getByText('Usage Insights')).toBeVisible();
  });

  it("keeps an ordinary account's display name out of the compact view", () => {
    renderTable({ ...baseUser, user_name: 'Ada Lovelace' }, { density: 'compact' });
    expect(screen.queryByText('Ada Lovelace')).toBeNull();
  });
});

describe('UserTable phone-only identity', () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it.each([
    ['+8613812345678', '+8613812345678'],
    [null, 'user-1'],
  ])(
    'requires the displayed account identifier before hard-deleting a user with phone %s',
    async (phone, identifier) => {
      const onHardDelete = vi.fn(async () => undefined);
      vi.mocked(getUserDetail).mockResolvedValueOnce(
        detailFixture({ email: null, phone, status: 'deleted' }),
      );
      vi.mocked(listModelVisibility).mockResolvedValueOnce({ models: [], applications: [] });
      renderTable({ ...baseUser, email: null, phone, status: 'deleted' }, { onHardDelete });
      fireEvent.click(screen.getByText(identifier));
      fireEvent.click(await screen.findByRole('button', { name: 'Permanently Delete' }));
      expect(dialog()).toHaveAccessibleName(`Permanently delete ${identifier}?`);
      const confirm = within(dialog()).getByRole('button', { name: 'Permanently delete' });
      expect(confirm).toBeDisabled();
      const input = screen.getByLabelText(`Type ${identifier} to confirm`);
      fireEvent.change(input, { target: { value: 'wrong-identity' } });
      expect(confirm).toBeDisabled();
      fireEvent.change(input, { target: { value: identifier } });
      expect(confirm).toBeEnabled();
      fireEvent.click(confirm);
      await waitFor(() => expect(onHardDelete).toHaveBeenCalledWith('user-1', ''));
      expect(onHardDelete).toHaveBeenCalledTimes(1);
    },
  );
});

describe('UserTable admin note', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(listModelVisibility).mockResolvedValue({ models: [], applications: [] });
    vi.mocked(apiUpdateUser).mockResolvedValue({
      user_id: 'user-1',
      updated_fields: ['admin_note'],
      message: 'ok',
    });
  });

  afterEach(() => {
    cleanup();
  });

  it('saves a trimmed admin note via onUpdate and refreshes the detail', async () => {
    vi.mocked(getUserDetail)
      .mockResolvedValueOnce(detailFixture({ admin_note: null }))
      .mockResolvedValueOnce(detailFixture({ admin_note: 'VIP customer' }));
    const onUpdate = vi.fn(async () => undefined);

    renderTable(baseUser, { onUpdate });

    await expand();
    // Editable in place, with no Edit step.
    const textarea = screen.getByLabelText('Admin note');
    expect(textarea.tagName).toBe('TEXTAREA');
    expect(screen.queryByRole('button', { name: 'Edit admin note' })).toBeNull();
    // No save bar until the note actually changes.
    expect(screen.queryByRole('button', { name: 'Save changes to admin note' })).toBeNull();

    fireEvent.change(textarea, { target: { value: '  VIP customer  ' } });
    const saveBtn = screen.getByRole('button', { name: 'Save changes to admin note' });
    expect(saveBtn).toBeEnabled();
    expect(onUpdate).not.toHaveBeenCalled();
    fireEvent.click(saveBtn);
    expect(screen.queryByRole('dialog')).toBeNull();

    await waitFor(() => {
      expect(onUpdate).toHaveBeenCalledWith('user-1', { admin_note: 'VIP customer' });
    });
    expect(onUpdate).toHaveBeenCalledTimes(1);
    // Detail is refetched so the panel reflects the persisted (trimmed) value.
    expect(getUserDetail).toHaveBeenCalledTimes(2);
    await waitFor(() => expect(screen.getByLabelText('Admin note')).toHaveValue('VIP customer'));
    expect(screen.queryByRole('button', { name: 'Save changes to admin note' })).toBeNull();
  });

  it('shows the save bar only while the trimmed note differs, and Discard restores it', async () => {
    vi.mocked(getUserDetail).mockResolvedValueOnce(detailFixture({ admin_note: 'old note' }));
    const onUpdate = vi.fn(async () => undefined);

    renderTable(baseUser, { onUpdate });

    await expand();
    const textarea = screen.getByLabelText('Admin note');
    expect(textarea).toHaveValue('old note');

    // Surrounding whitespace is trimmed away on save, so it is no change.
    fireEvent.change(textarea, { target: { value: '  old note ' } });
    expect(screen.queryByRole('button', { name: 'Save changes to admin note' })).toBeNull();

    fireEvent.change(textarea, { target: { value: 'new note' } });
    expect(screen.getByText('1 unsaved change')).toBeVisible();
    fireEvent.click(screen.getByRole('button', { name: 'Discard changes to admin note' }));
    expect(textarea).toHaveValue('old note');
    expect(screen.queryByRole('button', { name: 'Save changes to admin note' })).toBeNull();
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(onUpdate).not.toHaveBeenCalled();
  });

  it('clears an existing note by saving an empty value', async () => {
    vi.mocked(getUserDetail)
      .mockResolvedValueOnce(detailFixture({ admin_note: 'old note' }))
      .mockResolvedValueOnce(detailFixture({ admin_note: null }));
    const onUpdate = vi.fn(async () => undefined);

    renderTable(baseUser, { onUpdate });

    await expand();
    const textarea = screen.getByLabelText('Admin note');
    expect(textarea).toHaveValue('old note');

    fireEvent.change(textarea, { target: { value: '' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save changes to admin note' }));

    await waitFor(() => {
      expect(onUpdate).toHaveBeenCalledWith('user-1', { admin_note: null });
    });
    expect(onUpdate).toHaveBeenCalledTimes(1);
  });

  it('shows a note indicator in the table row when a user has an admin note', () => {
    renderTable({ ...baseUser, admin_note: 'keep an eye on this one' });
    const indicator = screen.getByLabelText('Has admin note');
    expect(indicator).toBeInTheDocument();
    expect(indicator).toHaveAttribute('title', 'Admin note: keep an eye on this one');
  });

  it('omits the note indicator when a user has no admin note', () => {
    renderTable({ ...baseUser, admin_note: null });
    expect(screen.queryByLabelText('Has admin note')).not.toBeInTheDocument();
  });

  it('does not duplicate the insight panels after repeated quota saves', async () => {
    // Regression: the automation/insights/recent-requests panels were keyed on
    // the same `u.id`, colliding among siblings. React then duplicated them on
    // each re-render (every quota save refetches the detail), stacking a new
    // copy of each box. Each panel must keep a single instance across saves.
    vi.mocked(getUserDetail)
      .mockResolvedValueOnce(detailFixture({ quota_daily_usd: 100 }))
      .mockResolvedValueOnce(detailFixture({ quota_daily_usd: 200 }))
      .mockResolvedValueOnce(detailFixture({ quota_daily_usd: 300 }))
      .mockResolvedValueOnce(detailFixture({ quota_daily_usd: 400 }));
    vi.mocked(apiUpdateUser).mockResolvedValue({
      user_id: 'user-1',
      updated_fields: ['quota_daily_cost_usd'],
      message: 'ok',
    });

    const onUpdate = vi.fn(async () => undefined);
    renderTable(baseUser, { onUpdate });

    fireEvent.click(screen.getByText('user@example.com'));
    await screen.findByText('Usage insights');

    for (const value of ['200', '300', '400']) {
      // The quota field is the first number input in the settings row.
      const quotaInput = screen.getAllByRole('spinbutton')[0];
      fireEvent.change(quotaInput, { target: { value } });
      fireEvent.click(screen.getByRole('button', { name: 'Save changes to account settings' }));
      await waitFor(() => {
        // The native amount, sent with the currency the detail was read in.
        expect(onUpdate).toHaveBeenCalledWith('user-1', {
          quota_daily_cost: Number(value),
          currency: 'USD',
        });
      });
      // The refetched value shows once the save is done and its draft is gone.
      await waitFor(() =>
        expect(
          screen.queryByRole('button', { name: 'Save changes to account settings' }),
        ).toBeNull(),
      );
      expect(screen.getByRole('spinbutton', { name: 'Daily quota (USD)' })).toHaveValue(
        Number(value),
      );
    }
    expect(onUpdate).toHaveBeenCalledTimes(3);

    // Each panel must appear exactly once. Assert on the panels' action
    // buttons, whose accessible names are unique and unambiguous (the table's
    // own "Automation" column header reads "Score ▸" while scoring is idle, so
    // it never collides with the panel here).
    expect(screen.getAllByRole('button', { name: 'Analyze usage' })).toHaveLength(1);
    expect(screen.getAllByRole('button', { name: 'View user turns' })).toHaveLength(1);
    expect(screen.getAllByRole('button', { name: 'Compute automation score' })).toHaveLength(1);
    expect(screen.getAllByText('Usage insights')).toHaveLength(1);
  });

  it('lets an admin note be edited for a non-active (suspended) user', async () => {
    const suspendedUser: UserRow = { ...baseUser, status: 'suspended' };
    vi.mocked(getUserDetail)
      .mockResolvedValueOnce(detailFixture({ status: 'suspended', admin_note: null }))
      .mockResolvedValueOnce(detailFixture({ status: 'suspended', admin_note: 'spam risk' }));
    const onUpdate = vi.fn(async () => undefined);

    renderTable(suspendedUser, { onUpdate });

    await expand();
    fireEvent.change(screen.getByLabelText('Admin note'), { target: { value: 'spam risk' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save changes to admin note' }));

    await waitFor(() => {
      expect(onUpdate).toHaveBeenCalledWith('user-1', { admin_note: 'spam risk' });
    });
  });
});

describe('UserTable ask-question column', () => {
  afterEach(() => {
    cleanup();
  });

  it('renders the ask-question tool fraction as a percentage', () => {
    renderTable(baseUser, {
      askQuestionFractions: {
        'user-1': { ask_question_fraction: 0.5, n_requests: 10, n_ask_requests: 5 },
      },
    });

    expect(screen.getByText('Ask-question')).toBeInTheDocument();
    const cell = screen.getByTitle(
      '5 of 10 opening requests (first 5 turns) offer an ask-question tool',
    );
    expect(cell).toHaveTextContent('50%');
  });
});

describe('UserTable input, output and cache hit columns', () => {
  afterEach(() => {
    cleanup();
  });

  it('shows the all-time input and output tokens and the approximate cache hit ratio', () => {
    renderTable({
      ...baseUser,
      usage_alltime_tokens: 1_700_000,
      usage_alltime_prompt_tokens: 1_500_000,
      usage_alltime_completion_tokens: 200_000,
      usage_alltime_cache_read_tokens: 1_250_000,
    });

    expect(screen.getByText('Input')).toBeInTheDocument();
    expect(screen.getByText('Output')).toBeInTheDocument();
    expect(screen.getByText('Cache hit')).toHaveAttribute(
      'title',
      expect.stringMatching(/^Approximate prompt-cache hit ratio/),
    );
    expect(screen.getByTitle('1,500,000 input tokens (all-time)')).toHaveTextContent('1.5M');
    expect(screen.getByTitle('200,000 output tokens (all-time)')).toHaveTextContent('200K');
    expect(
      screen.getByTitle(
        '≈ 1,250,000 of 1,500,000 input tokens read from a prompt cache (all-time)',
      ),
    ).toHaveTextContent('≈83%');
  });

  it('shows a dash while the totals load and for a user with no input tokens', () => {
    renderTable({
      ...baseUser,
      usage_alltime_prompt_tokens: null,
      usage_alltime_completion_tokens: null,
      usage_alltime_cache_read_tokens: null,
    });
    expect(screen.getByTitle('All-time input tokens not available')).toHaveTextContent('—');
    expect(screen.getByTitle('All-time output tokens not available')).toHaveTextContent('—');
    expect(screen.getByTitle('Cache hit ratio not available')).toHaveTextContent('—');
    cleanup();

    renderTable({
      ...baseUser,
      usage_alltime_prompt_tokens: 0,
      usage_alltime_completion_tokens: 0,
      usage_alltime_cache_read_tokens: 0,
    });
    expect(screen.getByTitle('No input tokens yet')).toHaveTextContent('—');
  });

  it('shows no ratio, and says why, when the cache reads exceed the input', () => {
    renderTable({
      ...baseUser,
      usage_alltime_prompt_tokens: 1000,
      usage_alltime_completion_tokens: 10,
      usage_alltime_cache_read_tokens: 4500,
    });
    expect(
      screen.getByTitle(
        '4,500 cache reads exceed the 1,000 input tokens recorded, so no ratio is shown',
      ),
    ).toHaveTextContent('—');
  });

  it('can be hidden from the Columns menu like any metric column', () => {
    renderTable(baseUser, { hiddenColumns: ['input', 'output', 'cacheHit'] });

    expect(screen.queryByText('Input')).not.toBeInTheDocument();
    expect(screen.queryByText('Output')).not.toBeInTheDocument();
    expect(screen.queryByText('Cache hit')).not.toBeInTheDocument();
    expect(screen.getByText('Tokens')).toBeInTheDocument();
  });
});

describe('UserDetailPanel activity stats gating', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(listModelVisibility).mockResolvedValue({ models: [], applications: [] });
  });

  afterEach(() => {
    cleanup();
  });

  it('defers the expensive activity stats to an on-demand button', async () => {
    vi.mocked(getUserDetail)
      // Initial expand: detail comes back without the gated stats.
      .mockResolvedValueOnce(detailFixture())
      // Button click: the opt-in fetch returns the computed stats.
      .mockResolvedValueOnce(
        detailFixture({ avg_turns: 2, avg_user_turns: 1.5, ask_question_fraction: 0.5 }),
      );

    renderTable(baseUser);
    fireEvent.click(screen.getByText('user@example.com'));

    // The panel opens with a button instead of paying for the stats up front.
    const button = await screen.findByRole('button', { name: 'Compute activity stats' });
    // Expand fetched the detail without opting into the expensive stats.
    expect(getUserDetail).toHaveBeenCalledTimes(1);
    expect(getUserDetail).toHaveBeenLastCalledWith('user-1');
    // No computed tile yet — only the table header carries these labels.
    expect(screen.getAllByText('Avg turns')).toHaveLength(1);

    fireEvent.click(button);

    // Clicking opts in, and the computed tiles render.
    await waitFor(() =>
      expect(
        screen.queryByRole('button', { name: 'Compute activity stats' }),
      ).not.toBeInTheDocument(),
    );
    expect(getUserDetail).toHaveBeenLastCalledWith('user-1', { includeActivityStats: true });
    expect(screen.getAllByText('Avg turns')).toHaveLength(2); // header + computed tile
    expect(screen.getByText('50%')).toBeInTheDocument();
  });
});

describe('UserDetailPanel models used', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(listModelVisibility).mockResolvedValue({ models: [], applications: [] });
  });

  afterEach(cleanup);

  it('says when the models are those of the newest requests only', async () => {
    vi.mocked(getUserDetail).mockResolvedValueOnce(
      detailFixture({ models_used: ['org/model-a'], models_used_capped: true }),
    );

    renderTable(baseUser);
    fireEvent.click(screen.getByText('user@example.com'));

    expect(await screen.findByText('model-a')).toBeInTheDocument();
    const label = screen.getByText('Models used', { exact: false });
    expect(label).toHaveTextContent('Models used · latest requests');
    expect(label).toHaveAttribute('title', expect.stringContaining('newest requests only'));
  });

  it('labels the models of all the recent requests plainly', async () => {
    vi.mocked(getUserDetail).mockResolvedValueOnce(detailFixture({ models_used: ['model-a'] }));

    renderTable(baseUser);
    fireEvent.click(screen.getByText('user@example.com'));

    expect(await screen.findByText('model-a')).toBeInTheDocument();
    const label = screen.getByText('Models used', { exact: false });
    expect(label).toHaveTextContent(/^Models used$/);
    expect(label).not.toHaveAttribute('title');
  });
});

describe('UserDetailPanel two-factor authentication', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(listModelVisibility).mockResolvedValue({ models: [], applications: [] });
  });

  afterEach(() => {
    cleanup();
  });

  it('has nothing to remove for an account without an authenticator app', async () => {
    vi.mocked(getUserDetail).mockResolvedValue(detailFixture({ two_factor_enabled: false }));

    renderTable(baseUser);
    await expand();

    expect(screen.getByText('Two-factor').nextSibling).toHaveTextContent('off');
    expect(screen.queryByRole('button', { name: 'Remove authenticator' })).not.toBeInTheDocument();
  });

  it('removes a lost device’s authenticator once the administrator confirms', async () => {
    vi.mocked(getUserDetail).mockResolvedValue(detailFixture({ two_factor_enabled: true }));
    vi.mocked(resetUserTwoFactor).mockResolvedValue({ user_id: 'user-1', removed: true });

    renderTable(baseUser);
    await expand();
    expect(screen.getByText('Two-factor').nextSibling).toHaveTextContent('on');
    fireEvent.click(screen.getByRole('button', { name: 'Remove authenticator' }));

    expect(dialog()).toHaveTextContent('Remove the authenticator app of user@example.com?');
    // Without an authenticator of their own, the administrator gives a password.
    clickInDialog('Remove');
    expect(await within(dialog()).findByRole('alert')).toHaveTextContent(
      'Enter your password to remove the authenticator.',
    );
    expect(resetUserTwoFactor).not.toHaveBeenCalled();
    fireEvent.change(within(dialog()).getByLabelText('Your password'), {
      target: { value: 'Hunter2hunter2' },
    });
    clickInDialog('Remove');

    await waitFor(() =>
      expect(
        screen.queryByRole('button', { name: 'Remove authenticator' }),
      ).not.toBeInTheDocument(),
    );
    expect(resetUserTwoFactor).toHaveBeenCalledExactlyOnceWith('user-1', 'Hunter2hunter2');
  });
});

describe('UserDetailPanel mobile number', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(listModelVisibility).mockResolvedValue({ models: [], applications: [] });
  });

  afterEach(() => {
    cleanup();
  });

  it('has nothing to remove for an account without a mobile number', async () => {
    vi.mocked(getUserDetail).mockResolvedValue(detailFixture({ phone: null }));

    renderTable(baseUser);
    await expand();

    expect(screen.queryByRole('button', { name: 'Remove mobile number' })).not.toBeInTheDocument();
  });

  it('removes a mobile number once the administrator confirms, then reads the account again', async () => {
    vi.mocked(getUserDetail).mockResolvedValue(detailFixture({ phone: '+8613812345678' }));
    vi.mocked(removeUserPhone).mockResolvedValue({
      user_id: 'user-1',
      message: 'Phone number removed from user@example.com.',
    });

    renderTable(baseUser);
    await expand();
    expect(
      screen.getByText(/\+8613812345678 signs in to this account with a code/),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Remove mobile number' }));

    expect(dialog()).toHaveTextContent('Remove the mobile number of user@example.com?');
    expect(dialog()).toHaveTextContent('Its sessions and API keys stay');
    // Without an authenticator of their own, the administrator gives a password.
    clickInDialog('Remove');
    expect(await within(dialog()).findByRole('alert')).toHaveTextContent(
      'Enter your password to remove the mobile number.',
    );
    expect(removeUserPhone).not.toHaveBeenCalled();
    const reads = vi.mocked(getUserDetail).mock.calls.length;
    vi.mocked(getUserDetail).mockResolvedValue(detailFixture({ phone: null }));
    fireEvent.change(within(dialog()).getByLabelText('Your password'), {
      target: { value: 'Hunter2hunter2' },
    });
    clickInDialog('Remove');

    await waitFor(() =>
      expect(
        screen.queryByRole('button', { name: 'Remove mobile number' }),
      ).not.toBeInTheDocument(),
    );
    expect(removeUserPhone).toHaveBeenCalledExactlyOnceWith('user-1', 'Hunter2hunter2');
    await waitFor(() => expect(vi.mocked(getUserDetail).mock.calls.length).toBe(reads + 1));
  });
});

describe('UserDetailPanel service account key', () => {
  const serviceAccount: UserRow = {
    ...baseUser,
    id: 'bot-1',
    email: null,
    login_name: 'nightly-bot',
    is_service_account: true,
  };

  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(listModelVisibility).mockResolvedValue({ models: [], applications: [] });
  });

  afterEach(() => {
    cleanup();
  });

  it('offers no rotation for a person’s account', async () => {
    vi.mocked(getUserDetail).mockResolvedValue(detailFixture());
    renderTable(baseUser);
    await expand();
    expect(screen.queryByRole('button', { name: 'Rotate key' })).not.toBeInTheDocument();
  });

  it('rotates the key once the administrator confirms, and shows the new one once', async () => {
    vi.mocked(getUserDetail).mockResolvedValue(
      detailFixture({
        id: 'bot-1',
        email: null,
        login_name: 'nightly-bot',
        has_key: true,
        key_prefix: 'hyi-oldprefi',
      }),
    );
    vi.mocked(rotateServiceAccountKey).mockResolvedValue({
      user_id: 'bot-1',
      api_key: 'hyi-newsecretvalue',
      key_prefix: 'hyi-newsecre',
      old_key_prefix: 'hyi-oldprefi',
      warning: 'Save it',
    });

    renderTable(serviceAccount);
    await expand('nightly-bot');
    fireEvent.click(screen.getByRole('button', { name: 'Rotate key' }));

    expect(dialog()).toHaveTextContent('Rotate the API key of nightly-bot?');
    clickInDialog('Rotate key');
    expect(await within(dialog()).findByRole('alert')).toHaveTextContent(
      'Enter your password to rotate this key.',
    );
    expect(rotateServiceAccountKey).not.toHaveBeenCalled();
    fireEvent.change(within(dialog()).getByLabelText('Your password'), {
      target: { value: 'Hunter2hunter2' },
    });
    clickInDialog('Rotate key');

    expect(await screen.findByLabelText('New API key')).toHaveTextContent('hyi-newsecretvalue');
    expect(rotateServiceAccountKey).toHaveBeenCalledExactlyOnceWith('bot-1', {
      keyPrefix: 'hyi-oldprefi',
      password: 'Hunter2hunter2',
    });
    // The detail is read again, so the panel names the new prefix.
    await waitFor(() => expect(getUserDetail).toHaveBeenCalledTimes(2));

    fireEvent.click(screen.getByRole('button', { name: 'Done' }));
    expect(screen.queryByLabelText('New API key')).not.toBeInTheDocument();
  });
});

describe('removing an authenticator, confirmed through single sign-on', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(listModelVisibility).mockResolvedValue({ models: [], applications: [] });
    vi.mocked(getUserDetail).mockResolvedValue(detailFixture({ two_factor_enabled: true }));
  });
  afterEach(() => {
    adminSso.current = null;
    cleanup();
  });

  it('spends the confirmation once the gateway removes it', async () => {
    const settle = confirmedSso();
    vi.mocked(resetUserTwoFactor).mockResolvedValue({ user_id: 'user-1', removed: true });
    renderTable(baseUser);
    await expand();
    fireEvent.click(screen.getByRole('button', { name: 'Remove authenticator' }));
    expect(within(dialog()).queryByLabelText('Your password')).not.toBeInTheDocument();
    clickInDialog('Remove');

    await waitFor(() => expect(resetUserTwoFactor).toHaveBeenCalledWith('user-1', undefined));
    await waitFor(() => expect(settle).toHaveBeenCalledWith());
  });

  it('spends it when the gateway refuses, keeping the reason in the dialog', async () => {
    const settle = confirmedSso();
    const refusal = Object.assign(new Error('Confirm your identity first.'), { statusCode: 400 });
    vi.mocked(resetUserTwoFactor).mockRejectedValue(refusal);
    renderTable(baseUser);
    await expand();
    fireEvent.click(screen.getByRole('button', { name: 'Remove authenticator' }));
    clickInDialog('Remove');

    expect(await within(dialog()).findByRole('alert')).toHaveTextContent(
      'Confirm your identity first.',
    );
    expect(settle).toHaveBeenCalledWith(refusal);
  });
});

describe('UserTable for an account without an email', () => {
  // The first-run administrator: a login name, no email address.
  const setupAdmin: UserRow = {
    ...baseUser,
    id: 'admin-1',
    email: null,
    login_name: 'admin',
    user_name: 'Ops',
    role: 'admin',
    status: 'deleted',
  };

  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(listModelVisibility).mockResolvedValue({ models: [], applications: [] });
    vi.mocked(getUserDetail).mockResolvedValue(
      detailFixture({
        id: 'admin-1',
        email: null,
        login_name: 'admin',
        user_name: 'Ops',
        role: 'admin',
        status: 'deleted',
      }),
    );
  });

  afterEach(() => {
    cleanup();
  });

  it('names the row by login name and confirms a permanent delete with it', async () => {
    const onHardDelete = vi.fn(async () => undefined);
    renderTable(setupAdmin, { onHardDelete });

    // The identity column: the login name, with the display name under it.
    fireEvent.click(screen.getByTitle('admin'));
    fireEvent.click(await screen.findByRole('button', { name: 'Permanently Delete' }));

    expect(dialog()).toHaveAccessibleName('Permanently delete admin?');
    expect(within(dialog()).getByText(/Type the user's\s+username/)).toBeInTheDocument();
    const confirm = screen.getByRole('textbox', { name: 'Type admin to confirm' });
    const dialogSubmit = within(dialog()).getByRole('button', { name: 'Permanently delete' });
    expect(dialogSubmit).toBeDisabled();

    // The display name is not an identifier, so it does not confirm.
    fireEvent.change(confirm, { target: { value: 'Ops' } });
    expect(dialogSubmit).toBeDisabled();
    fireEvent.change(confirm, { target: { value: 'admin' } });
    expect(dialogSubmit).toBeEnabled();

    // An administrator: the signed-in administrator confirms with a password.
    fireEvent.change(within(dialog()).getByLabelText('Your password'), {
      target: { value: 'my-password' },
    });
    fireEvent.click(dialogSubmit);
    await waitFor(() => expect(onHardDelete).toHaveBeenCalledWith('admin-1', '', 'my-password'));
  });
});

describe('UserTable actions on an administrator', () => {
  const administrator: UserRow = { ...baseUser, role: 'admin' };

  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(listModelVisibility).mockResolvedValue({ models: [], applications: [] });
  });

  afterEach(() => {
    adminSso.current = null;
    cleanup();
  });

  function typePassword(value: string) {
    fireEvent.change(within(dialog()).getByLabelText('Your password'), { target: { value } });
  }

  it('asks before approving an administrator, and sends the password', async () => {
    const onApprove = vi.fn(async () => undefined);
    renderTable({ ...administrator, status: 'pending_approval' }, { onApprove });

    fireEvent.click(screen.getByRole('button', { name: 'Approve' }));
    expect(dialog()).toHaveAccessibleName('Approve the administrator user@example.com?');
    clickInDialog('Approve');
    expect(await within(dialog()).findByRole('alert')).toHaveTextContent(
      'Enter your password to confirm.',
    );
    expect(onApprove).not.toHaveBeenCalled();

    typePassword('my-password');
    clickInDialog('Approve');
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(onApprove).toHaveBeenCalledTimes(1);
    expect(onApprove).toHaveBeenCalledWith('user-1', 'my-password');
  });

  it('asks before reactivating or resuming an administrator', async () => {
    vi.mocked(getUserDetail).mockResolvedValue(
      detailFixture({ role: 'admin', status: 'suspended' }),
    );
    const onUpdate = vi.fn(async () => undefined);
    renderTable({ ...administrator, status: 'suspended' }, { onUpdate });
    await expand();

    fireEvent.click(screen.getByRole('button', { name: 'Reactivate' }));
    expect(dialog()).toHaveAccessibleName('Reactivate the administrator user@example.com?');
    expect(onUpdate).not.toHaveBeenCalled();
    typePassword('my-password');
    clickInDialog('Reactivate');
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(onUpdate).toHaveBeenCalledWith('user-1', { status: 'active', password: 'my-password' });
    cleanup();

    vi.mocked(getUserDetail).mockResolvedValue(detailFixture({ role: 'admin', status: 'deleted' }));
    const onResume = vi.fn(async () => undefined);
    renderTable({ ...administrator, status: 'deleted' }, { onResume });
    await expand();

    fireEvent.click(screen.getByRole('button', { name: 'Resume' }));
    expect(dialog()).toHaveAccessibleName('Resume the administrator user@example.com?');
    typePassword('my-password');
    clickInDialog('Resume');
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(onResume).toHaveBeenCalledWith('user-1', 'my-password');
  });

  it('suspends or deletes an administrator only with the password', async () => {
    vi.mocked(getUserDetail).mockResolvedValue(detailFixture({ role: 'admin' }));
    const onSuspend = vi.fn(async () => undefined);
    const onDelete = vi.fn(async () => undefined);
    renderTable(administrator, { onSuspend, onDelete });
    await expand();

    fireEvent.click(screen.getByRole('button', { name: 'Suspend' }));
    expect(dialog()).toHaveTextContent('suspending it takes that access away');
    clickInDialog('Suspend');
    expect(await within(dialog()).findByRole('alert')).toHaveTextContent(
      'Enter your password to confirm.',
    );
    expect(onSuspend).not.toHaveBeenCalled();
    typePassword('my-password');
    clickInDialog('Suspend');
    await waitFor(() => expect(onSuspend).toHaveBeenCalledWith('user-1', null, 'my-password'));

    await expand();
    fireEvent.click(screen.getByRole('button', { name: 'Delete' }));
    fireEvent.change(screen.getByLabelText('Reason for deletion (required)'), {
      target: { value: 'left' },
    });
    typePassword('my-password');
    clickInDialog('Delete');
    await waitFor(() => expect(onDelete).toHaveBeenCalledWith('user-1', 'left', 'my-password'));
  });

  it('sends an empty password when single sign-on confirms, and spends it', async () => {
    const settle = confirmedSso();
    const onApprove = vi.fn(async () => undefined);
    renderTable({ ...administrator, status: 'pending_approval' }, { onApprove });

    fireEvent.click(screen.getByRole('button', { name: 'Approve' }));
    expect(within(dialog()).queryByLabelText('Your password')).not.toBeInTheDocument();
    clickInDialog('Approve');

    await waitFor(() => expect(onApprove).toHaveBeenCalledWith('user-1', ''));
    await waitFor(() => expect(settle).toHaveBeenCalledWith());
  });

  it('rejects a pending administrator only with the password', async () => {
    const onReject = vi.fn(async () => undefined);
    renderTable({ ...administrator, status: 'pending_approval' }, { onReject });

    fireEvent.click(screen.getByRole('button', { name: 'Reject' }));
    expect(dialog()).toHaveTextContent('a rejected account is never approved');
    fireEvent.change(screen.getByLabelText('Reason for rejection (required)'), {
      target: { value: 'not on the team' },
    });
    clickInDialog('Reject');
    expect(await within(dialog()).findByRole('alert')).toHaveTextContent(
      'Enter your password to confirm.',
    );
    expect(onReject).not.toHaveBeenCalled();

    typePassword('my-password');
    clickInDialog('Reject');
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(onReject).toHaveBeenCalledExactlyOnceWith('user-1', 'not on the team', 'my-password');
  });
});

describe('UserTable giving an account its role back', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(listModelVisibility).mockResolvedValue({ models: [], applications: [] });
  });

  afterEach(() => {
    adminSso.current = null;
    cleanup();
  });

  function typePassword(value: string) {
    fireEvent.change(within(dialog()).getByLabelText('Your password'), { target: { value } });
  }

  /** The gateway's answer to a write it asks the administrator to confirm. */
  const askedFor = (action: string) =>
    new APIError(
      'ADMIN_CONFIRMATION_REQUIRED',
      `${action} needs your confirmation: your password, or the code or single sign-on your account confirms with.`,
      403,
    );

  it.each(['pro', 'internal'] as const)(
    'asks before approving, reactivating or resuming an account with the %s role',
    async (role) => {
      const withRole: UserRow = { ...baseUser, role };
      const onApprove = vi.fn(async () => undefined);
      renderTable({ ...withRole, status: 'pending_approval' }, { onApprove });

      fireEvent.click(screen.getByRole('button', { name: 'Approve' }));
      expect(dialog()).toHaveAccessibleName(`Approve user@example.com with the ${role} role?`);
      expect(dialog()).toHaveTextContent(`The account has the ${role} role`);
      clickInDialog('Approve');
      expect(await within(dialog()).findByRole('alert')).toHaveTextContent(
        'Enter your password to confirm.',
      );
      expect(onApprove).not.toHaveBeenCalled();
      typePassword('my-password');
      clickInDialog('Approve');
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
      expect(onApprove).toHaveBeenCalledExactlyOnceWith('user-1', 'my-password');
      cleanup();

      vi.mocked(getUserDetail).mockResolvedValue(detailFixture({ role, status: 'suspended' }));
      const onUpdate = vi.fn(async () => undefined);
      renderTable({ ...withRole, status: 'suspended' }, { onUpdate });
      await expand();
      fireEvent.click(screen.getByRole('button', { name: 'Reactivate' }));
      expect(dialog()).toHaveAccessibleName(`Reactivate user@example.com with the ${role} role?`);
      expect(onUpdate).not.toHaveBeenCalled();
      typePassword('my-password');
      clickInDialog('Reactivate');
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
      expect(onUpdate).toHaveBeenCalledExactlyOnceWith('user-1', {
        status: 'active',
        password: 'my-password',
      });
      cleanup();

      vi.mocked(getUserDetail).mockResolvedValue(detailFixture({ role, status: 'deleted' }));
      const onResume = vi.fn(async () => undefined);
      renderTable({ ...withRole, status: 'deleted' }, { onResume });
      await expand();
      fireEvent.click(screen.getByRole('button', { name: 'Resume' }));
      expect(dialog()).toHaveAccessibleName(`Resume user@example.com with the ${role} role?`);
      expect(onResume).not.toHaveBeenCalled();
      typePassword('my-password');
      clickInDialog('Resume');
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
      expect(onResume).toHaveBeenCalledExactlyOnceWith('user-1', 'my-password');
    },
  );

  it('asks when the gateway asks to confirm an approval, and approves with the password', async () => {
    const asked = askedFor('Approving user@example.com as an administrator (ADMIN_EMAILS)');
    const onApprove = vi
      .fn<(userId: string, password?: string) => Promise<void>>()
      .mockRejectedValueOnce(asked)
      .mockResolvedValueOnce(undefined);
    renderTable({ ...baseUser, status: 'pending_approval' }, { onApprove });

    // Free in the list: written on the click, until the gateway asks.
    fireEvent.click(screen.getByRole('button', { name: 'Approve' }));
    expect(await screen.findByRole('dialog')).toHaveAccessibleName('Approve user@example.com?');
    expect(dialog()).toHaveTextContent(asked.message);
    expect(toast.error).not.toHaveBeenCalled();
    expect(onApprove).toHaveBeenCalledExactlyOnceWith('user-1');

    typePassword('my-password');
    clickInDialog('Approve');
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(onApprove.mock.calls).toEqual([['user-1'], ['user-1', 'my-password']]);
    expect(toast.error).not.toHaveBeenCalled();
  });

  it('asks when the gateway asks to confirm a reactivation or a resume', async () => {
    vi.mocked(getUserDetail).mockResolvedValue(detailFixture({ status: 'suspended' }));
    const onUpdate = vi
      .fn<(userId: string, patch: UpdateUserData) => Promise<void>>()
      .mockRejectedValueOnce(askedFor('Reactivating user@example.com with the internal role'))
      .mockResolvedValueOnce(undefined);
    renderTable({ ...baseUser, status: 'suspended' }, { onUpdate });
    await expand();

    fireEvent.click(screen.getByRole('button', { name: 'Reactivate' }));
    expect(await screen.findByRole('dialog')).toHaveAccessibleName('Reactivate user@example.com?');
    typePassword('my-password');
    clickInDialog('Reactivate');
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(onUpdate.mock.calls).toEqual([
      ['user-1', { status: 'active' }],
      ['user-1', { status: 'active', password: 'my-password' }],
    ]);
    cleanup();

    vi.mocked(getUserDetail).mockResolvedValue(detailFixture({ status: 'deleted' }));
    const onResume = vi
      .fn<(userId: string, password?: string) => Promise<void>>()
      .mockRejectedValueOnce(askedFor('Resuming user@example.com with the pro role'))
      .mockResolvedValueOnce(undefined);
    renderTable({ ...baseUser, status: 'deleted' }, { onResume });
    await expand();

    fireEvent.click(screen.getByRole('button', { name: 'Resume' }));
    expect(await screen.findByRole('dialog')).toHaveAccessibleName('Resume user@example.com?');
    typePassword('my-password');
    clickInDialog('Resume');
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(onResume.mock.calls).toEqual([['user-1'], ['user-1', 'my-password']]);
    // Asked in a dialog, never toasted. (The open panel's own reads may toast.)
    expect(toast.error).not.toHaveBeenCalledWith(
      expect.stringContaining('needs your confirmation'),
    );
  });

  it('toasts any other refusal of a direct write, and asks nothing', async () => {
    const onApprove = vi
      .fn<(userId: string, password?: string) => Promise<void>>()
      .mockRejectedValueOnce(new APIError('HTTP_409', 'User is not pending approval', 409));
    renderTable({ ...baseUser, status: 'pending_approval' }, { onApprove });

    fireEvent.click(screen.getByRole('button', { name: 'Approve' }));
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith('User is not pending approval'));
    expect(screen.queryByRole('dialog')).toBeNull();
  });
});

describe('UserTable column visibility', () => {
  afterEach(() => {
    cleanup();
  });

  it('drops hidden metric columns and their empty group header', () => {
    renderTable(baseUser, {
      hiddenColumns: ['avgTurns', 'avgUserTurns', 'askQuestion', 'automation'],
    });

    expect(screen.queryByText('Ask-question')).not.toBeInTheDocument();
    expect(screen.queryByText('Avg turns')).not.toBeInTheDocument();
    expect(screen.queryByText('Behavior')).not.toBeInTheDocument();
    // Columns that were not hidden stay.
    expect(screen.getByText('Requests')).toBeInTheDocument();
    expect(screen.getByText('Spend (USD)')).toBeInTheDocument();
  });
});

describe('UserTable account settings: in place, written by Save', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(listModelVisibility).mockResolvedValue({ models: [], applications: [] });
    vi.mocked(getUserDetail).mockResolvedValue(
      detailFixture({ role: 'free', quota_daily_usd: 100, max_concurrent_requests: null }),
    );
  });

  afterEach(() => {
    cleanup();
  });

  async function renderAccountSettings(
    onUpdate: (userId: string, patch: UpdateUserData) => Promise<void> = vi.fn(
      async () => undefined,
    ),
  ) {
    renderTable(baseUser, { onUpdate });
    await expand();
    return onUpdate;
  }

  function saveAccount() {
    fireEvent.click(screen.getByRole('button', { name: 'Save changes to account settings' }));
  }

  it('refuses an emptied daily quota instead of saving it as 0', async () => {
    const onUpdate = await renderAccountSettings();
    const quota = screen.getByRole('spinbutton', { name: 'Daily quota (USD)' });
    fireEvent.change(quota, { target: { value: '' } });

    // The change is visible and explained, and Save waits until it is fixed.
    expect(screen.getByText('Enter a daily quota in USD. Use 0 to allow no spend.')).toBeVisible();
    expect(quota).toHaveAttribute('aria-invalid', 'true');
    expect(screen.getByText('Fix the daily quota before saving.')).toBeVisible();
    expect(screen.getByRole('button', { name: 'Save changes to account settings' })).toBeDisabled();
    expect(quota).toHaveValue(null);
    expect(onUpdate).not.toHaveBeenCalled();

    // Fixing it clears the error, and Save sends the real value.
    fireEvent.change(quota, { target: { value: '25' } });
    expect(screen.queryByText('Fix the daily quota before saving.')).toBeNull();
    saveAccount();
    await waitFor(() =>
      expect(onUpdate).toHaveBeenCalledExactlyOnceWith('user-1', {
        quota_daily_cost: 25,
        currency: 'USD',
      }),
    );
  });

  it('refuses a negative daily quota', async () => {
    const onUpdate = await renderAccountSettings();
    fireEvent.change(screen.getByRole('spinbutton', { name: 'Daily quota (USD)' }), {
      target: { value: '-5' },
    });
    expect(screen.getByText('Enter a daily quota of 0 or more.')).toBeVisible();
    expect(screen.getByRole('button', { name: 'Save changes to account settings' })).toBeDisabled();
    expect(onUpdate).not.toHaveBeenCalled();
  });

  it('still allows a deliberate zero quota', async () => {
    const onUpdate = await renderAccountSettings();
    fireEvent.change(screen.getByRole('spinbutton', { name: 'Daily quota (USD)' }), {
      target: { value: '0' },
    });
    saveAccount();
    await waitFor(() =>
      expect(onUpdate).toHaveBeenCalledWith('user-1', { quota_daily_cost: 0, currency: 'USD' }),
    );
    expect(onUpdate).toHaveBeenCalledTimes(1);
  });

  it('leaves an unsaved (null) quota out of a save that changes other fields', async () => {
    // A lower role saves on the click; a higher one asks for the password first.
    vi.mocked(getUserDetail).mockResolvedValue(
      detailFixture({ role: 'internal', quota_daily_usd: null, max_concurrent_requests: null }),
    );
    const onUpdate = await renderAccountSettings();
    chooseOption('Role', 'Pro');
    expect(screen.getByText('1 unsaved change')).toBeVisible();
    saveAccount();
    await waitFor(() =>
      expect(onUpdate).toHaveBeenCalledExactlyOnceWith('user-1', { role: 'pro' }),
    );
  });

  it('edits role, quota and concurrency in place, writing nothing until Save', async () => {
    const onUpdate = await renderAccountSettings();

    // No Edit step, and no save bar until something changes.
    expect(screen.queryByRole('button', { name: /^Edit / })).toBeNull();
    expect(screen.getByRole('combobox', { name: 'Role' })).toHaveTextContent('Free');
    expect(screen.getByRole('spinbutton', { name: 'Daily quota (USD)' })).toHaveValue(100);
    const maxConcurrent = screen.getByRole('spinbutton', { name: 'Max concurrent' });
    expect(maxConcurrent).toHaveValue(null);
    expect(maxConcurrent).toHaveAttribute('placeholder', 'Role default');
    expect(screen.queryByRole('button', { name: /^Save changes/ })).toBeNull();

    chooseOption('Role', 'Pro');
    expect(screen.getByText('1 unsaved change')).toBeVisible();
    expect(screen.getByRole('button', { name: 'Save changes to account settings' })).toBeEnabled();
    expect(onUpdate).not.toHaveBeenCalled();
  });

  it('Discard drops the drafts and writes nothing', async () => {
    const onUpdate = await renderAccountSettings();
    chooseOption('Role', 'Pro');
    expect(screen.getByText('1 unsaved change')).toBeVisible();

    fireEvent.click(screen.getByRole('button', { name: 'Discard changes to account settings' }));
    expect(screen.getByRole('combobox', { name: 'Role' })).toHaveTextContent('Free');
    expect(screen.queryByRole('button', { name: /^Save changes/ })).toBeNull();
    expect(onUpdate).not.toHaveBeenCalled();
  });

  it('treats a value typed back to its saved value as no change', async () => {
    await renderAccountSettings();
    const quota = screen.getByRole('spinbutton', { name: 'Daily quota (USD)' });
    fireEvent.change(quota, { target: { value: '250' } });
    expect(screen.getByText('1 unsaved change')).toBeVisible();
    fireEvent.change(quota, { target: { value: '100' } });
    expect(screen.queryByText('1 unsaved change')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Save changes to account settings' })).toBeNull();
  });

  it('lets a refresh show through a note typed back to its saved text', async () => {
    vi.mocked(getUserDetail)
      .mockResolvedValueOnce(detailFixture({ role: 'internal', admin_note: null }))
      .mockResolvedValueOnce(detailFixture({ role: 'pro', admin_note: 'Set elsewhere' }));
    await renderAccountSettings();
    const note = screen.getByLabelText('Admin note');
    fireEvent.change(note, { target: { value: 'draft' } });
    fireEvent.change(note, { target: { value: '' } });
    expect(screen.queryByRole('button', { name: 'Save changes to admin note' })).toBeNull();

    chooseOption('Role', 'Pro');
    saveAccount();
    await waitFor(() => expect(getUserDetail).toHaveBeenCalledTimes(2));

    await waitFor(() => expect(screen.getByLabelText('Admin note')).toHaveValue('Set elsewhere'));
    expect(screen.queryByRole('button', { name: 'Save changes to admin note' })).toBeNull();
  });

  it('writes every changed field in one patch on Save, with no confirmation', async () => {
    vi.mocked(getUserDetail).mockResolvedValue(
      detailFixture({ role: 'internal', quota_daily_usd: 100, max_concurrent_requests: null }),
    );
    const onUpdate = await renderAccountSettings();
    chooseOption('Role', 'Pro');
    fireEvent.change(screen.getByRole('spinbutton', { name: 'Max concurrent' }), {
      target: { value: '4' },
    });
    expect(screen.getByText('2 unsaved changes')).toBeVisible();
    expect(onUpdate).not.toHaveBeenCalled();

    vi.mocked(getUserDetail).mockResolvedValueOnce(
      detailFixture({ role: 'pro', max_concurrent_requests: 4 }),
    );
    saveAccount();
    expect(screen.queryByRole('dialog')).toBeNull();
    await waitFor(() => expect(screen.queryByRole('button', { name: /^Save changes/ })).toBeNull());
    expect(onUpdate).toHaveBeenCalledTimes(1);
    expect(onUpdate).toHaveBeenCalledWith('user-1', { role: 'pro', max_concurrent_requests: 4 });
    expect(screen.getByRole('combobox', { name: 'Role' })).toHaveTextContent('Pro');
    expect(screen.getByRole('spinbutton', { name: 'Max concurrent' })).toHaveValue(4);
  });

  it('keeps the open user while its save runs, and opens another one only after', async () => {
    const other: UserRow = {
      ...baseUser,
      id: 'user-2',
      email: 'other@example.com',
      user_name: 'Other',
    };
    vi.mocked(getUserDetail).mockImplementation(async (userId: string) =>
      userId === 'user-2'
        ? detailFixture({ id: 'user-2', email: 'other@example.com', role: 'pro' })
        : detailFixture({ role: 'internal', quota_daily_usd: 100, max_concurrent_requests: null }),
    );
    let finish!: () => void;
    const onUpdate = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          finish = resolve;
        }),
    );
    renderTable(baseUser, { onUpdate, users: [baseUser, other] });
    await expand();
    chooseOption('Role', 'Pro');
    saveAccount();
    expect(onUpdate).toHaveBeenCalledWith('user-1', { role: 'pro' });

    // The save belongs to the open user: another row waits until it ends, so
    // the saved values never land on a different user's panel.
    fireEvent.click(screen.getByText('other@example.com'));
    expect(getUserDetail).not.toHaveBeenCalledWith('user-2');
    expect(
      screen.getByRole('button', { name: 'Save changes to account settings' }),
    ).toHaveTextContent('Saving…');

    finish();
    await waitFor(() =>
      expect(screen.queryByRole('button', { name: 'Save changes to account settings' })).toBeNull(),
    );
    fireEvent.click(screen.getByText('other@example.com'));
    await waitFor(() => expect(getUserDetail).toHaveBeenCalledWith('user-2'));
    expect(onUpdate).toHaveBeenCalledTimes(1);
  });

  it('holds the fields, Save and Discard while the save is in flight, and writes once', async () => {
    vi.mocked(getUserDetail).mockResolvedValue(
      detailFixture({ role: 'internal', quota_daily_usd: 100, max_concurrent_requests: null }),
    );
    let finish!: () => void;
    const onUpdate = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          finish = resolve;
        }),
    );
    await renderAccountSettings(onUpdate);
    chooseOption('Role', 'Pro');
    saveAccount();

    const saving = screen.getByRole('button', { name: 'Save changes to account settings' });
    expect(saving).toHaveTextContent('Saving…');
    expect(saving).toBeDisabled();
    expect(
      screen.getByRole('button', { name: 'Discard changes to account settings' }),
    ).toBeDisabled();
    expect(screen.getByRole('combobox', { name: 'Role' })).toBeDisabled();
    // The write flow is shared, but the untouched note does not show a save bar.
    expect(screen.getByRole('textbox', { name: 'Admin note' })).toBeDisabled();
    expect(screen.queryByRole('button', { name: 'Save changes to admin note' })).toBeNull();
    fireEvent.click(saving);
    expect(onUpdate).toHaveBeenCalledTimes(1);

    finish();
    await waitFor(() =>
      expect(screen.queryByRole('button', { name: 'Save changes to account settings' })).toBeNull(),
    );
    expect(onUpdate).toHaveBeenCalledTimes(1);
  });

  it('shows a failed save beside its bar, keeps the drafts, and saves them again', async () => {
    const onUpdate = vi
      .fn<(userId: string, patch: UpdateUserData) => Promise<void>>()
      .mockRejectedValueOnce(new Error('quota must be positive'))
      .mockResolvedValueOnce(undefined);
    await renderAccountSettings(onUpdate);
    fireEvent.change(screen.getByRole('spinbutton', { name: 'Daily quota (USD)' }), {
      target: { value: '250' },
    });
    saveAccount();

    expect(await screen.findByRole('alert')).toHaveTextContent('quota must be positive');
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(screen.getByRole('spinbutton', { name: 'Daily quota (USD)' })).toHaveValue(250);
    expect(screen.getByText('1 unsaved change')).toBeVisible();

    saveAccount();
    await waitFor(() => expect(onUpdate).toHaveBeenCalledTimes(2));
    expect(onUpdate).toHaveBeenLastCalledWith('user-1', {
      quota_daily_cost: 250,
      currency: 'USD',
    });
    await waitFor(() => expect(screen.queryByRole('alert')).toBeNull());
  });
});

describe('UserTable account settings in a CNY runtime', () => {
  // The native quota (700 CNY) is what an admin reads, edits, reviews and
  // sends; `quota_daily_usd` (100) is the legacy USD figure and never shows.
  const cnyDetail = (overrides: Partial<UserDetail> = {}) =>
    detailFixture({
      currency: 'CNY',
      role: 'free',
      quota_daily: 700,
      quota_daily_usd: 100,
      max_concurrent_requests: null,
      ...overrides,
    });

  function renderCnyTable(onUpdate: (userId: string, patch: UpdateUserData) => Promise<void>) {
    return render(
      <SiteConfigProvider initialConfig={cnyConfig}>
        <UserTable {...tableProps(baseUser, { onUpdate })} />
      </SiteConfigProvider>,
    );
  }

  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(listModelVisibility).mockResolvedValue({ models: [], applications: [] });
    vi.mocked(getUserDetail).mockResolvedValue(cnyDetail());
  });

  afterEach(() => {
    cleanup();
  });

  it('shows the native quota, with its currency', async () => {
    renderCnyTable(vi.fn(async () => undefined));
    await expand();

    // The panel edits in place, so the quota is the native amount and the
    // legacy USD figure is never the field's value or label.
    expect(screen.getByRole('spinbutton', { name: 'Daily quota (CNY)' })).toHaveValue(700);
    expect(screen.queryByLabelText('Daily quota (USD)')).toBeNull();
    expect(screen.getByText('¥700.00/d')).toBeInTheDocument();
  });

  it('sends the native quota in CNY, and Discard keeps the saved amount', async () => {
    const onUpdate = vi.fn(async () => undefined);
    renderCnyTable(onUpdate);
    await expand();

    const quota = screen.getByRole('spinbutton', { name: 'Daily quota (CNY)' });
    expect(quota).toHaveValue(700);
    fireEvent.change(quota, { target: { value: '800' } });
    expect(screen.getByText('1 unsaved change')).toBeVisible();
    expect(onUpdate).not.toHaveBeenCalled();

    vi.mocked(getUserDetail).mockResolvedValueOnce(cnyDetail({ quota_daily: 800 }));
    fireEvent.click(screen.getByRole('button', { name: 'Save changes to account settings' }));
    await waitFor(() => expect(onUpdate).toHaveBeenCalledTimes(1));
    expect(onUpdate).toHaveBeenCalledWith('user-1', { quota_daily_cost: 800, currency: 'CNY' });
    await waitFor(() =>
      expect(screen.getByRole('spinbutton', { name: 'Daily quota (CNY)' })).toHaveValue(800),
    );
  });

  it('Discard keeps the saved native quota and writes nothing', async () => {
    const onUpdate = vi.fn(async () => undefined);
    renderCnyTable(onUpdate);
    await expand();
    fireEvent.change(screen.getByRole('spinbutton', { name: 'Daily quota (CNY)' }), {
      target: { value: '900' },
    });

    fireEvent.click(screen.getByRole('button', { name: 'Discard changes to account settings' }));
    expect(screen.getByRole('spinbutton', { name: 'Daily quota (CNY)' })).toHaveValue(700);
    expect(onUpdate).not.toHaveBeenCalled();
  });

  it('shows the saved native quota when the refetch after a save fails', async () => {
    const onUpdate = vi.fn(async () => undefined);
    renderCnyTable(onUpdate);
    await expand();
    fireEvent.change(screen.getByRole('spinbutton', { name: 'Daily quota (CNY)' }), {
      target: { value: '850' },
    });
    vi.mocked(getUserDetail).mockRejectedValueOnce(new Error('offline'));
    fireEvent.click(screen.getByRole('button', { name: 'Save changes to account settings' }));

    await waitFor(() =>
      expect(onUpdate).toHaveBeenCalledWith('user-1', {
        quota_daily_cost: 850,
        currency: 'CNY',
      }),
    );
    await waitFor(() =>
      expect(screen.getByRole('spinbutton', { name: 'Daily quota (CNY)' })).toHaveValue(850),
    );
  });

  it('assumes no USD default for an unset CNY quota and asks for a CNY amount', async () => {
    // Lowering the role saves on the click; raising one asks for the password.
    vi.mocked(getUserDetail).mockResolvedValue(
      cnyDetail({ quota_daily: null, quota_daily_usd: null, role: 'internal' }),
    );
    const onUpdate = vi.fn(async () => undefined);
    renderCnyTable(onUpdate);
    await expand();

    const quota = screen.getByRole('spinbutton', { name: 'Daily quota (CNY)' });
    // An unset CNY quota is empty, not the gateway's 100 USD default.
    expect(quota).toHaveValue(null);
    expect(screen.queryByRole('button', { name: 'Save changes to account settings' })).toBeNull();

    // Typing and emptying it again is still no change: nothing is sent.
    fireEvent.change(quota, { target: { value: '5' } });
    // A number typed in is a native CNY draft, offered for saving like any other.
    expect(screen.getByRole('button', { name: 'Save changes to account settings' })).toBeEnabled();
    fireEvent.change(quota, { target: { value: '' } });
    expect(screen.queryByRole('button', { name: 'Save changes to account settings' })).toBeNull();

    chooseOption('Role', 'Pro');
    fireEvent.click(screen.getByRole('button', { name: 'Save changes to account settings' }));
    await waitFor(() => expect(onUpdate).toHaveBeenCalledWith('user-1', { role: 'pro' }));
  });

  it('explains an emptied quota in CNY', async () => {
    renderCnyTable(vi.fn(async () => undefined));
    await expand();
    fireEvent.change(screen.getByRole('spinbutton', { name: 'Daily quota (CNY)' }), {
      target: { value: '' },
    });
    expect(screen.getByText('Enter a daily quota in CNY. Use 0 to allow no spend.')).toBeVisible();
  });
});

describe('UserTable suspension message', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(listModelVisibility).mockResolvedValue({ models: [], applications: [] });
  });

  afterEach(() => {
    cleanup();
  });

  it('edits the message in place and saves it on Save', async () => {
    vi.mocked(getUserDetail)
      .mockResolvedValueOnce(detailFixture({ status: 'suspended', suspension_message: 'Spam' }))
      .mockResolvedValueOnce(
        detailFixture({ status: 'suspended', suspension_message: 'Contact support' }),
      );
    const onUpdate = vi.fn(async () => undefined);
    renderTable({ ...baseUser, status: 'suspended' }, { onUpdate });
    await expand();

    const message = screen.getByRole('textbox', { name: 'Suspension message' });
    expect(message).toHaveValue('Spam');
    expect(screen.queryByRole('button', { name: 'Edit suspension message' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Save changes to suspension message' })).toBeNull();
    fireEvent.change(message, { target: { value: ' Contact support ' } });
    expect(onUpdate).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Save changes to suspension message' }));

    expect(screen.queryByRole('dialog')).toBeNull();
    await waitFor(() => expect(message).toHaveValue('Contact support'));
    expect(onUpdate).toHaveBeenCalledTimes(1);
    expect(onUpdate).toHaveBeenCalledWith('user-1', { suspension_message: 'Contact support' });
    expect(message).toHaveValue('Contact support');
    expect(screen.queryByRole('button', { name: 'Save changes to suspension message' })).toBeNull();
  });

  it('says what an emptied message means, and clears it on Save', async () => {
    vi.mocked(getUserDetail).mockResolvedValue(
      detailFixture({ status: 'suspended', suspension_message: 'Spam' }),
    );
    const onUpdate = vi.fn(async () => undefined);
    renderTable({ ...baseUser, status: 'suspended' }, { onUpdate });
    await expand();

    expect(screen.queryByText(/default suspension notice/)).toBeNull();
    fireEvent.change(screen.getByRole('textbox', { name: 'Suspension message' }), {
      target: { value: '   ' },
    });
    expect(screen.getByText(/default suspension notice/)).toBeVisible();
    fireEvent.click(screen.getByRole('button', { name: 'Save changes to suspension message' }));
    await waitFor(() =>
      expect(onUpdate).toHaveBeenCalledWith('user-1', { suspension_message: null }),
    );
  });

  it('shows a failed message save beside its bar, keeps the draft, and saves it again', async () => {
    vi.mocked(getUserDetail).mockResolvedValue(
      detailFixture({ status: 'suspended', suspension_message: 'Spam' }),
    );
    const onUpdate = vi
      .fn<(userId: string, patch: UpdateUserData) => Promise<void>>()
      .mockRejectedValueOnce(new Error('backend unavailable'))
      .mockResolvedValueOnce(undefined);
    renderTable({ ...baseUser, status: 'suspended' }, { onUpdate });
    await expand();

    const message = screen.getByRole('textbox', { name: 'Suspension message' });
    fireEvent.change(message, { target: { value: 'Contact support' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save changes to suspension message' }));

    expect(await screen.findByRole('alert')).toHaveTextContent('backend unavailable');
    expect(message).toHaveValue('Contact support');
    // Only the bar that saved shows the failure.
    expect(screen.queryByRole('button', { name: 'Save changes to admin note' })).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Save changes to suspension message' }));
    await waitFor(() => expect(onUpdate).toHaveBeenCalledTimes(2));
    expect(onUpdate).toHaveBeenLastCalledWith('user-1', { suspension_message: 'Contact support' });
    await waitFor(() => expect(screen.queryByRole('alert')).toBeNull());
  });
});

describe('UserTable opening the account a link names', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(listModelVisibility).mockResolvedValue({ models: [], applications: [] });
    vi.mocked(getUserDetail).mockResolvedValue(detailFixture());
  });

  afterEach(() => {
    cleanup();
  });

  it('opens the account once the list shows it', async () => {
    const onOpenedFromLink = vi.fn();
    // Still loading: nothing to open yet.
    const { rerender } = renderTable(baseUser, {
      users: [],
      openUserId: 'user-1',
      onOpenedFromLink,
    });
    expect(getUserDetail).not.toHaveBeenCalled();
    expect(onOpenedFromLink).not.toHaveBeenCalled();

    rerender(<UserTable {...tableProps(baseUser, { openUserId: 'user-1', onOpenedFromLink })} />);

    expect(await screen.findByRole('textbox', { name: 'Admin note' })).toBeInTheDocument();
    expect(getUserDetail).toHaveBeenCalledWith('user-1');
    expect(onOpenedFromLink).toHaveBeenCalledTimes(1);
  });

  it('leaves the account closed after the admin closes it, when the list is fetched again', async () => {
    const { rerender } = renderTable(baseUser, { openUserId: 'user-1' });
    await screen.findByRole('textbox', { name: 'Admin note' });

    fireEvent.click(screen.getByText('user@example.com'));
    expect(screen.queryByRole('textbox', { name: 'Admin note' })).toBeNull();

    // A refetch hands the table a new list holding the same account.
    rerender(<UserTable {...tableProps({ ...baseUser }, { openUserId: 'user-1' })} />);

    expect(screen.queryByRole('textbox', { name: 'Admin note' })).toBeNull();
    expect(getUserDetail).toHaveBeenCalledTimes(1);
  });

  const other: UserRow = {
    ...baseUser,
    id: 'user-2',
    email: 'other@example.com',
    user_name: 'Other',
  };

  it('keeps a late answer for the linked account out of the row the admin opened instead', async () => {
    let answerLinked!: (detail: UserDetail) => void;
    vi.mocked(getUserDetail).mockImplementation((userId: string) =>
      userId === 'user-1'
        ? new Promise<UserDetail>((resolve) => {
            answerLinked = resolve;
          })
        : Promise.resolve(
            detailFixture({ id: 'user-2', email: 'other@example.com', admin_note: 'Other note' }),
          ),
    );
    renderTable(baseUser, { users: [baseUser, other], openUserId: 'user-1' });
    await waitFor(() => expect(getUserDetail).toHaveBeenCalledWith('user-1'));

    // The admin opens another account before the linked one has loaded.
    fireEvent.click(screen.getByText('other@example.com'));
    expect(await screen.findByRole('textbox', { name: 'Admin note' })).toHaveValue('Other note');

    await act(async () => answerLinked(detailFixture({ admin_note: 'Linked note' })));

    expect(screen.getByRole('textbox', { name: 'Admin note' })).toHaveValue('Other note');
  });

  it('keeps the row the admin opened instead when the linked account fails late', async () => {
    let failLinked!: (error: Error) => void;
    vi.mocked(getUserDetail).mockImplementation((userId: string) =>
      userId === 'user-1'
        ? new Promise<UserDetail>((_, reject) => {
            failLinked = reject;
          })
        : Promise.resolve(detailFixture({ id: 'user-2', email: 'other@example.com' })),
    );
    renderTable(baseUser, { users: [baseUser, other], openUserId: 'user-1' });
    await waitFor(() => expect(getUserDetail).toHaveBeenCalledWith('user-1'));

    fireEvent.click(screen.getByText('other@example.com'));
    await screen.findByRole('textbox', { name: 'Admin note' });

    await act(async () => failLinked(new Error('Not found')));

    expect(screen.getByRole('textbox', { name: 'Admin note' })).toBeInTheDocument();
    // Its failure no longer concerns anything on screen.
    expect(toast.error).not.toHaveBeenCalledWith(
      expect.stringContaining('Could not open this user'),
    );
  });

  it('says when the account a link names cannot be loaded', async () => {
    vi.mocked(getUserDetail).mockRejectedValue(new Error('Request failed (500)'));
    renderTable(baseUser, { openUserId: 'user-1' });

    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith('Could not open this user: Request failed (500)'),
    );
    expect(screen.getByText('user@example.com').closest('tr')).toHaveAttribute(
      'aria-expanded',
      'false',
    );
  });

  it('says when a clicked account cannot be loaded', async () => {
    vi.mocked(getUserDetail).mockRejectedValue(new Error('Request failed (500)'));
    renderTable(baseUser);

    fireEvent.click(screen.getByText('user@example.com'));

    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith('Could not open this user: Request failed (500)'),
    );
    expect(screen.getByText('user@example.com').closest('tr')).toHaveAttribute(
      'aria-expanded',
      'false',
    );
  });

  it('waits for a write in flight before opening the account a link names', async () => {
    let finish!: () => void;
    const onApprove = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          finish = resolve;
        }),
    );
    const pending: UserRow = { ...other, status: 'pending_approval' };
    const props = { users: [pending, baseUser], onApprove };
    const { rerender } = renderTable(baseUser, props);
    fireEvent.click(screen.getByRole('button', { name: 'Approve' }));

    // A link names an account while the approval is still running.
    rerender(<UserTable {...tableProps(baseUser, { ...props, openUserId: 'user-1' })} />);
    expect(getUserDetail).not.toHaveBeenCalled();

    finish();
    expect(await screen.findByRole('textbox', { name: 'Admin note' })).toBeInTheDocument();
    expect(getUserDetail).toHaveBeenCalledWith('user-1');
  });

  it('opens no account when no link names one', () => {
    renderTable(baseUser);

    expect(getUserDetail).not.toHaveBeenCalled();
    expect(screen.queryByRole('textbox', { name: 'Admin note' })).toBeNull();
  });
});

describe('UserTable account actions', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(listModelVisibility).mockResolvedValue({ models: [], applications: [] });
  });

  afterEach(() => {
    cleanup();
  });

  it('approves a pending user on the click, without expanding the row', async () => {
    const onApprove = vi.fn(async () => undefined);
    renderTable({ ...baseUser, status: 'pending_approval' }, { onApprove });

    fireEvent.click(screen.getByRole('button', { name: 'Approve' }));
    expect(screen.queryByRole('dialog')).toBeNull();
    await waitFor(() => expect(onApprove).toHaveBeenCalledTimes(1));
    expect(onApprove).toHaveBeenCalledWith('user-1');
    // Approving from the row does not expand it.
    expect(getUserDetail).not.toHaveBeenCalled();
    expect(toast.error).not.toHaveBeenCalled();
  });

  it('holds Approve and Reject while an approval runs', async () => {
    let finish!: () => void;
    const onApprove = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          finish = resolve;
        }),
    );
    renderTable({ ...baseUser, status: 'pending_approval' }, { onApprove });

    fireEvent.click(screen.getByRole('button', { name: 'Approve' }));
    expect(screen.getByRole('button', { name: 'Approve' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Reject' })).toBeDisabled();
    expect(onApprove).toHaveBeenCalledTimes(1);

    finish();
    await waitFor(() => expect(screen.getByRole('button', { name: 'Approve' })).toBeEnabled());
    expect(screen.getByRole('button', { name: 'Reject' })).toBeEnabled();
    expect(onApprove).toHaveBeenCalledTimes(1);
  });

  it('toasts a failed approval, and approves on the next click', async () => {
    const onApprove = vi
      .fn<(userId: string) => Promise<void>>()
      .mockRejectedValueOnce(new Error('User is not pending approval'))
      .mockResolvedValueOnce(undefined);
    renderTable({ ...baseUser, status: 'pending_approval' }, { onApprove });

    fireEvent.click(screen.getByRole('button', { name: 'Approve' }));
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith('User is not pending approval'));
    expect(screen.queryByRole('dialog')).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Approve' }));
    await waitFor(() => expect(onApprove).toHaveBeenCalledTimes(2));
    expect(toast.error).toHaveBeenCalledTimes(1);
  });

  it('rejects only with a reason', async () => {
    const onReject = vi.fn(async () => undefined);
    renderTable({ ...baseUser, status: 'pending_approval' }, { onReject });

    fireEvent.click(screen.getByRole('button', { name: 'Reject' }));
    expect(dialog()).toHaveAccessibleName('Reject user@example.com?');
    clickInDialog('Reject');
    expect(await within(dialog()).findByRole('alert')).toHaveTextContent(
      'Enter a reason for the rejection.',
    );
    expect(onReject).not.toHaveBeenCalled();

    fireEvent.change(screen.getByLabelText('Reason for rejection (required)'), {
      target: { value: '  not a student  ' },
    });
    clickInDialog('Reject');
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(onReject).toHaveBeenCalledTimes(1);
    expect(onReject).toHaveBeenCalledWith('user-1', 'not a student');
  });

  it('suspends with the optional message after confirming, and Cancel writes nothing', async () => {
    vi.mocked(getUserDetail).mockResolvedValue(detailFixture());
    const onSuspend = vi.fn(async () => undefined);
    renderTable(baseUser, { onSuspend });
    await expand();

    fireEvent.click(screen.getByRole('button', { name: 'Suspend' }));
    expect(dialog()).toHaveAccessibleName('Suspend user@example.com?');
    expect(dialog()).toHaveTextContent('unable to authenticate or use their API key');
    // Safe initial focus: the dismissing button.
    expect(within(dialog()).getByRole('button', { name: 'Cancel' })).toHaveFocus();
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(onSuspend).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: 'Suspend' }));
    fireEvent.change(screen.getByLabelText('Message shown to the user at login (optional)'), {
      target: { value: '  Policy violation  ' },
    });
    clickInDialog('Suspend');
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(onSuspend).toHaveBeenCalledTimes(1);
    expect(onSuspend).toHaveBeenCalledWith('user-1', 'Policy violation');
    // The panel collapses after a status change.
    expect(screen.queryByRole('textbox', { name: 'Admin note' })).toBeNull();
  });

  it('sends a null suspension message when none is typed', async () => {
    vi.mocked(getUserDetail).mockResolvedValue(detailFixture());
    const onSuspend = vi.fn(async () => undefined);
    renderTable(baseUser, { onSuspend });
    await expand();
    fireEvent.click(screen.getByRole('button', { name: 'Suspend' }));
    clickInDialog('Suspend');
    await waitFor(() => expect(onSuspend).toHaveBeenCalledWith('user-1', null));
  });

  it('reactivates a suspended user on the click, through one status update', async () => {
    vi.mocked(getUserDetail).mockResolvedValue(detailFixture({ status: 'suspended' }));
    const onUpdate = vi.fn(async () => undefined);
    renderTable({ ...baseUser, status: 'suspended' }, { onUpdate });
    await expand();

    fireEvent.click(screen.getByRole('button', { name: 'Reactivate' }));
    expect(screen.queryByRole('dialog')).toBeNull();
    await waitFor(() => expect(onUpdate).toHaveBeenCalledTimes(1));
    expect(onUpdate).toHaveBeenCalledWith('user-1', { status: 'active' });
    // The panel collapses after a status change.
    await waitFor(() => expect(screen.queryByRole('textbox', { name: 'Admin note' })).toBeNull());
  });

  it('resumes a deleted user on the click, and says beforehand that keys stay revoked', async () => {
    vi.mocked(getUserDetail).mockResolvedValue(detailFixture({ status: 'deleted' }));
    const onResume = vi.fn(async () => undefined);
    renderTable({ ...baseUser, status: 'deleted' }, { onResume });
    await expand();

    expect(screen.getByText(/its API keys stay revoked/)).toBeVisible();
    fireEvent.click(screen.getByRole('button', { name: 'Resume' }));
    expect(screen.queryByRole('dialog')).toBeNull();
    await waitFor(() => expect(onResume).toHaveBeenCalledTimes(1));
    expect(onResume).toHaveBeenCalledWith('user-1');
    await waitFor(() => expect(screen.queryByRole('textbox', { name: 'Admin note' })).toBeNull());
  });

  it('keeps the panel open and toasts a failed reactivation', async () => {
    vi.mocked(getUserDetail).mockResolvedValue(detailFixture({ status: 'suspended' }));
    const onUpdate = vi
      .fn<(userId: string, patch: UpdateUserData) => Promise<void>>()
      .mockRejectedValueOnce(new Error('backend unavailable'));
    renderTable({ ...baseUser, status: 'suspended' }, { onUpdate });
    await expand();

    fireEvent.click(screen.getByRole('button', { name: 'Reactivate' }));
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith('backend unavailable'));
    expect(screen.getByRole('textbox', { name: 'Admin note' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Reactivate' })).toBeEnabled();
  });

  it('deletes only with a reason, keeps the dialog on failure, and retries', async () => {
    vi.mocked(getUserDetail).mockResolvedValue(detailFixture());
    const onDelete = vi
      .fn<(userId: string, reason: string) => Promise<void>>()
      .mockRejectedValueOnce(new Error('backend unavailable'))
      .mockResolvedValueOnce(undefined);
    renderTable(baseUser, { onDelete });
    await expand();

    fireEvent.click(screen.getByRole('button', { name: 'Delete' }));
    expect(dialog()).toHaveAccessibleName('Delete user@example.com?');
    expect(dialog()).toHaveTextContent('revoke API keys, purge sessions');
    const confirm = within(dialog()).getByRole('button', { name: 'Delete' });
    expect(confirm).toBeDisabled();
    expect(onDelete).not.toHaveBeenCalled();

    const reason = screen.getByLabelText('Reason for deletion (required)');
    expect(reason).toBeRequired();
    fireEvent.change(reason, { target: { value: 'spam' } });
    expect(confirm).toBeEnabled();
    clickInDialog('Delete');
    expect(await within(dialog()).findByText('backend unavailable')).toBeInTheDocument();
    expect(onDelete).toHaveBeenCalledTimes(1);
    // The typed reason survives the failure, so the retry sends it again.
    expect(screen.getByLabelText('Reason for deletion (required)')).toHaveValue('spam');

    clickInDialog('Delete');
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(onDelete).toHaveBeenCalledTimes(2);
    expect(onDelete).toHaveBeenLastCalledWith('user-1', 'spam');
  });

  it('cancelling a permanent delete writes nothing', async () => {
    vi.mocked(getUserDetail).mockResolvedValue(detailFixture({ status: 'deleted' }));
    const onHardDelete = vi.fn(async () => undefined);
    renderTable({ ...baseUser, status: 'deleted' }, { onHardDelete });
    await expand();

    fireEvent.click(screen.getByRole('button', { name: 'Permanently Delete' }));
    fireEvent.change(screen.getByLabelText('Type user@example.com to confirm'), {
      target: { value: 'user@example.com' },
    });
    fireEvent.change(screen.getByLabelText('Reason (optional, audit trail)'), {
      target: { value: 'GDPR request' },
    });
    clickInDialog('Cancel');
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(onHardDelete).not.toHaveBeenCalled();

    // Reopening starts afresh: the typed confirmation is not remembered.
    fireEvent.click(screen.getByRole('button', { name: 'Permanently Delete' }));
    expect(within(dialog()).getByRole('button', { name: 'Permanently delete' })).toBeDisabled();
    fireEvent.change(screen.getByLabelText('Type user@example.com to confirm'), {
      target: { value: 'user@example.com' },
    });
    fireEvent.change(screen.getByLabelText('Reason (optional, audit trail)'), {
      target: { value: ' GDPR request ' },
    });
    clickInDialog('Permanently delete');
    await waitFor(() => expect(onHardDelete).toHaveBeenCalledWith('user-1', 'GDPR request'));
    expect(onHardDelete).toHaveBeenCalledTimes(1);
  });

  it('refuses to act on a user who has left the list while the dialog was open', async () => {
    const onReject = vi.fn(async () => undefined);
    const pending: UserRow = { ...baseUser, status: 'pending_approval' };
    const { rerender } = render(<UserTable {...tableProps(pending, { onReject })} />);

    fireEvent.click(screen.getByRole('button', { name: 'Reject' }));
    fireEvent.change(screen.getByLabelText('Reason for rejection (required)'), {
      target: { value: 'not a student' },
    });
    rerender(<UserTable {...tableProps(pending, { onReject, users: [] })} />);
    clickInDialog('Reject');

    expect(await within(dialog()).findByRole('alert')).toHaveTextContent(
      'user@example.com is no longer in the list.',
    );
    expect(onReject).not.toHaveBeenCalled();
  });
});

describe('UserTable reverted drafts', () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });
  it('follows a refreshed quota after the edit was reverted by hand', async () => {
    vi.mocked(listModelVisibility).mockResolvedValue({ models: [], applications: [] });
    vi.mocked(getUserDetail)
      .mockResolvedValueOnce(detailFixture())
      .mockResolvedValueOnce(detailFixture({ quota_daily_usd: 250, admin_note: 'saved note' }));
    renderTable();
    await expand();
    const quota = screen.getByRole('spinbutton', { name: 'Daily quota (USD)' });
    fireEvent.change(quota, { target: { value: '200' } });
    fireEvent.change(quota, { target: { value: '100' } });
    expect(screen.queryByRole('button', { name: 'Save changes to account settings' })).toBeNull();
    fireEvent.change(screen.getByLabelText('Admin note'), { target: { value: 'saved note' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save changes to admin note' }));
    await waitFor(() => expect(quota).toHaveValue(250));
    expect(screen.queryByRole('button', { name: 'Save changes to account settings' })).toBeNull();
  });
});

describe('UserTable reverted text drafts', () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });
  it.each([
    ['Admin note', 'admin note', 'Suspension message', 'suspension message'],
    ['Suspension message', 'suspension message', 'Admin note', 'admin note'],
  ])(
    'refreshes %s after its trimmed draft is reverted',
    async (label, target, otherLabel, otherTarget) => {
      vi.mocked(listModelVisibility).mockResolvedValue({ models: [], applications: [] });
      vi.mocked(getUserDetail)
        .mockResolvedValueOnce(
          detailFixture({ status: 'suspended', admin_note: 'old', suspension_message: 'old' }),
        )
        .mockResolvedValueOnce(
          detailFixture({
            status: 'suspended',
            admin_note: 'updated',
            suspension_message: 'updated',
          }),
        );
      renderTable({ ...baseUser, status: 'suspended' });
      await expand();
      const field = screen.getByLabelText(label);
      fireEvent.change(field, { target: { value: 'draft' } });
      fireEvent.change(field, { target: { value: ' old ' } });
      expect(field).toHaveValue(' old ');
      expect(screen.queryByRole('button', { name: `Save changes to ${target}` })).toBeNull();
      fireEvent.change(screen.getByLabelText(otherLabel), { target: { value: 'updated' } });
      fireEvent.click(screen.getByRole('button', { name: `Save changes to ${otherTarget}` }));
      await waitFor(() => expect(field).toHaveValue('updated'));
      expect(screen.queryByRole('button', { name: `Save changes to ${target}` })).toBeNull();
    },
  );
});

describe('UserTable independent account drafts', () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });
  it('keeps other unsaved fields when a quota edit is reverted', async () => {
    vi.mocked(listModelVisibility).mockResolvedValue({ models: [], applications: [] });
    vi.mocked(getUserDetail).mockResolvedValue(detailFixture());
    const onUpdate = vi.fn(async () => undefined);
    renderTable(baseUser, { onUpdate });
    await expand();
    const quota = screen.getByRole('spinbutton', { name: 'Daily quota (USD)' });
    fireEvent.change(quota, { target: { value: '200' } });
    fireEvent.change(screen.getByRole('spinbutton', { name: 'Max concurrent' }), {
      target: { value: '4' },
    });
    fireEvent.change(quota, { target: { value: '100' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save changes to account settings' }));
    await waitFor(() =>
      expect(onUpdate).toHaveBeenCalledExactlyOnceWith('user-1', { max_concurrent_requests: 4 }),
    );
  });
});

describe('UserTable batch approval', () => {
  const pending = (id: string, email: string): UserRow => ({
    ...baseUser,
    id,
    email,
    status: 'pending_approval',
  });
  const userA = pending('user-a', 'a@example.com');
  const userB = pending('user-b', 'b@example.com');
  const activeC: UserRow = { ...baseUser, id: 'user-c', email: 'c@example.com' };
  const SELECT_ALL = 'Select all pending users on this page';

  beforeEach(() => {
    vi.clearAllMocks();
  });

  afterEach(() => {
    cleanup();
  });

  it('offers a checkbox on pending rows only, and none on a page without them', () => {
    const { unmount } = renderTable(userA, { users: [userA, activeC, userB] });

    expect(screen.getByRole('checkbox', { name: 'Select a@example.com' })).toBeInTheDocument();
    expect(screen.getByRole('checkbox', { name: 'Select b@example.com' })).toBeInTheDocument();
    expect(screen.queryByRole('checkbox', { name: 'Select c@example.com' })).toBeNull();
    expect(screen.getByRole('checkbox', { name: SELECT_ALL })).toBeInTheDocument();
    unmount();

    renderTable(activeC, { users: [activeC] });
    expect(screen.queryByRole('checkbox')).toBeNull();
  });

  it('selects rows without opening them, and selects or clears the whole page', () => {
    renderTable(userA, { users: [userA, userB] });
    const all = screen.getByRole('checkbox', { name: SELECT_ALL }) as HTMLInputElement;

    fireEvent.click(screen.getByRole('checkbox', { name: 'Select a@example.com' }));
    expect(screen.getByText('1 pending user selected')).toBeInTheDocument();
    expect(getUserDetail).not.toHaveBeenCalled();
    expect(all.checked).toBe(false);
    expect(all.indeterminate).toBe(true);

    fireEvent.click(all);
    expect(screen.getByText('2 pending users selected')).toBeInTheDocument();
    expect(all.checked).toBe(true);
    expect(all.indeterminate).toBe(false);

    fireEvent.click(screen.getByRole('button', { name: 'Clear selection' }));
    expect(screen.queryByRole('button', { name: 'Approve selected' })).toBeNull();
    expect(screen.getByRole('checkbox', { name: 'Select a@example.com' })).not.toBeChecked();
  });

  it('names the users it will approve, approves them in one call, then clears the selection', async () => {
    const onApproveMany = vi.fn(async () => undefined);
    renderTable(userA, { users: [userA, activeC, userB], onApproveMany });

    fireEvent.click(screen.getByRole('checkbox', { name: SELECT_ALL }));
    fireEvent.click(screen.getByRole('button', { name: 'Approve selected' }));

    const confirm = screen.getByRole('dialog', { name: 'Approve 2 users?' });
    const listed = within(within(confirm).getByRole('list', { name: 'Users to approve' }))
      .getAllByRole('listitem')
      .map((item) => item.textContent);
    expect(listed).toEqual(['a@example.com', 'b@example.com']);
    expect(onApproveMany).not.toHaveBeenCalled();

    fireEvent.click(within(confirm).getByRole('button', { name: 'Approve 2' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(onApproveMany).toHaveBeenCalledExactlyOnceWith(['user-a', 'user-b']);
    expect(screen.queryByRole('button', { name: 'Approve selected' })).toBeNull();
  });

  it('keeps a failed approval in its confirmation, with the selection intact', async () => {
    const onApproveMany = vi.fn(async () => {
      throw new Error('Database not configured');
    });
    renderTable(userA, { users: [userA, userB], onApproveMany });

    fireEvent.click(screen.getByRole('checkbox', { name: 'Select b@example.com' }));
    fireEvent.click(screen.getByRole('button', { name: 'Approve selected' }));
    const confirm = screen.getByRole('dialog', { name: 'Approve b@example.com?' });
    fireEvent.click(within(confirm).getByRole('button', { name: 'Approve' }));

    expect(await within(confirm).findByRole('alert')).toHaveTextContent('Database not configured');
    expect(onApproveMany).toHaveBeenCalledExactlyOnceWith(['user-b']);
    expect(toast.error).not.toHaveBeenCalled();
    expect(screen.getByText('1 pending user selected')).toBeInTheDocument();
  });

  it('drops a row from the selection once it is no longer pending', () => {
    const props = tableProps(userA, { users: [userA, userB] });
    const { rerender } = render(<UserTable {...props} />);
    fireEvent.click(screen.getByRole('checkbox', { name: SELECT_ALL }));
    expect(screen.getByText('2 pending users selected')).toBeInTheDocument();

    // A refetch shows user-a approved, here or by another admin.
    rerender(<UserTable {...props} users={[{ ...userA, status: 'active' }, userB]} />);

    expect(screen.getByText('1 pending user selected')).toBeInTheDocument();
    expect(screen.queryByRole('checkbox', { name: 'Select a@example.com' })).toBeNull();
  });

  it('approves only the rows still pending when the list changed under the dialog', async () => {
    const onApproveMany = vi.fn(async () => undefined);
    const props = tableProps(userA, { users: [userA, userB], onApproveMany });
    const { rerender } = render(<UserTable {...props} />);
    fireEvent.click(screen.getByRole('checkbox', { name: SELECT_ALL }));
    fireEvent.click(screen.getByRole('button', { name: 'Approve selected' }));

    rerender(<UserTable {...props} users={[{ ...userA, status: 'active' }, userB]} />);
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Approve 2' }));

    await waitFor(() => expect(onApproveMany).toHaveBeenCalledExactlyOnceWith(['user-b']));
  });

  it('holds the selection controls while the approval runs', async () => {
    let finish: () => void = () => undefined;
    const onApproveMany = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          finish = resolve;
        }),
    );
    renderTable(userA, { users: [userA, userB], onApproveMany });
    fireEvent.click(screen.getByRole('checkbox', { name: 'Select a@example.com' }));
    fireEvent.click(screen.getByRole('button', { name: 'Approve selected' }));
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Approve' }));

    await waitFor(() =>
      expect(screen.getByRole('checkbox', { name: 'Select b@example.com' })).toBeDisabled(),
    );
    expect(screen.getByRole('checkbox', { name: SELECT_ALL })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Approve selected' })).toBeDisabled();

    finish();
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(screen.getByRole('checkbox', { name: 'Select b@example.com' })).toBeEnabled();
  });
});
