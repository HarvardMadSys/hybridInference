import '@testing-library/jest-dom/vitest';
import type { ReactNode } from 'react';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, describe, expect, it, vi } from 'vitest';

vi.mock('@/lib/api/admin', () => ({
  listUserTags: vi.fn(),
  listModelVisibility: vi.fn(),
  createUserTag: vi.fn(),
  updateUserTag: vi.fn(),
  deleteUserTag: vi.fn(),
  previewUserTagRule: vi.fn(),
  runUserTagRule: vi.fn(),
}));

import {
  deleteUserTag,
  listModelVisibility,
  listUserTags,
  previewUserTagRule,
  runUserTagRule,
  updateUserTag,
  type UserTag,
} from '@/lib/api/admin';
import { USER_TAGS_QUERY_KEY } from './hooks/useUserTags';
import { UserTagsPanel, draftError, draftOf, draftWrite } from './UserTagsPanel';
import { typeInto } from '@/test-utils/typeInto';

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

const unattended: UserTag = {
  name: 'unattended',
  description: 'Sends requests around the clock.',
  system: true,
  quota_daily_cost: null,
  quota_monthly_cost: null,
  currency: 'USD',
  max_concurrent_requests: null,
  allowed_models: null,
  auto_enabled: true,
  auto_window_hours: 12,
  auto_min_active_hours: 12,
  manual_members: 1,
  auto_members: 3,
  dismissed_members: 1,
  created_at: '2026-11-27T00:00:00Z',
  updated_at: '2026-11-27T00:00:00Z',
};

const lab: UserTag = {
  ...unattended,
  name: 'lab-a',
  description: '',
  system: false,
  quota_daily_cost: 5,
  max_concurrent_requests: 2,
  allowed_models: ['model-a'],
  auto_enabled: false,
  manual_members: 2,
  auto_members: 0,
  dismissed_members: 0,
};

function renderPanel(onShowMembers = vi.fn(), activeTag: string | null = null) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  render(<UserTagsPanel activeTag={activeTag} onShowMembers={onShowMembers} />, { wrapper });
  return Object.assign(onShowMembers, { client });
}

describe('the draft', () => {
  it('creates with every field and names the currency with an amount', () => {
    const draft = { ...draftOf(null), name: 'lab-b', quotaDaily: '2.5', maxConcurrent: '3' };
    expect(draftWrite(draft, null, 'USD')).toEqual({
      description: '',
      quota_daily_cost: 2.5,
      quota_monthly_cost: null,
      currency: 'USD',
      max_concurrent_requests: 3,
      allowed_models: null,
      auto_enabled: false,
      auto_window_hours: 12,
      auto_min_active_hours: 12,
    });
  });

  it.each([
    [{ name: 'Bad Name' }, true, /lowercase/],
    [{ quotaDaily: '-1' }, false, /daily quota/],
    [{ maxConcurrent: '0' }, false, /concurrent/],
    [{ restrictModels: true, allowedModels: [] }, false, /at least one model/],
    [{ windowHours: '200' }, false, /window/],
    [{ windowHours: '6', minActiveHours: '7' }, false, /at most its window/],
  ])('refuses %o', (patch, creating, message) => {
    expect(draftError({ ...draftOf(lab), ...patch }, creating)).toMatch(message);
  });
});

describe('a tag whose amounts could not be converted', () => {
  // A set quota reads 0 and an unset one is empty.
  const flagged = draftOf({ ...lab, quota_daily_cost: 0, amounts_need_review: true });
  const both = { ...flagged, quotaMonthly: '0' };

  it('sends both quotas once either was entered again', () => {
    expect(draftWrite({ ...flagged, quotaDaily: '12' }, flagged, 'USD', true)).toEqual({
      quota_daily_cost: 12,
      quota_monthly_cost: null,
      currency: 'USD',
    });
    expect(draftWrite({ ...flagged, description: 'x' }, flagged, 'USD', true)).toEqual({
      description: 'x',
    });
  });

  it('refuses to save a quota left at its unread 0', () => {
    expect(draftError({ ...flagged, quotaDaily: '12' }, false, flagged)).toBeNull();
    expect(draftError({ ...both, quotaDaily: '12' }, false, both)).toMatch(/monthly quota again/);
    expect(draftError({ ...both, quotaDaily: '12', quotaMonthly: '0.00' }, false, both)).toBeNull();
    expect(draftError({ ...both, quotaDaily: '12', quotaMonthly: '' }, false, both)).toBeNull();
    expect(draftError({ ...both, description: 'x' }, false, both)).toBeNull();
  });
});

it('lists the tags with their members, and a tag shows its members in the table', async () => {
  vi.mocked(listUserTags).mockResolvedValue({ tags: [unattended, lab], currency: 'USD' });
  const onShowMembers = renderPanel();

  const chip = await screen.findByRole('button', { name: /unattended\s*4/ });
  fireEvent.click(chip);
  expect(onShowMembers).toHaveBeenCalledWith('unattended');
});

it('saves the limits an administrator sets on a tag', async () => {
  vi.mocked(listUserTags).mockResolvedValue({ tags: [unattended, lab], currency: 'USD' });
  vi.mocked(listModelVisibility).mockResolvedValue({ models: [], applications: [] });
  vi.mocked(updateUserTag).mockResolvedValue({ ...unattended, max_concurrent_requests: 2 });
  renderPanel();

  fireEvent.click(await screen.findByRole('button', { name: 'Manage tags' }));
  const row = screen.getByTestId('user-tag-unattended');
  expect(within(row).getByText('No limits')).toBeInTheDocument();
  expect(
    within(row).getByText('Automatic: requests in every one of the last 12 hours'),
  ).toBeInTheDocument();
  // A built-in tag cannot be deleted.
  expect(within(row).queryByRole('button', { name: 'Delete' })).not.toBeInTheDocument();

  fireEvent.click(within(row).getByRole('button', { name: 'Edit' }));
  fireEvent.change(screen.getByLabelText('Daily quota'), { target: { value: '5' } });
  fireEvent.change(screen.getByLabelText('Max concurrent requests'), { target: { value: '2' } });
  fireEvent.click(screen.getByRole('button', { name: 'Save' }));

  await waitFor(() =>
    expect(updateUserTag).toHaveBeenCalledWith('unattended', {
      quota_daily_cost: 5,
      currency: 'USD',
      max_concurrent_requests: 2,
    }),
  );
});

it('writes only the edited field after another administrator changed the tag', async () => {
  vi.mocked(listUserTags).mockResolvedValueOnce({ tags: [lab], currency: 'USD' });
  vi.mocked(listModelVisibility).mockResolvedValue({ models: [], applications: [] });
  vi.mocked(updateUserTag).mockResolvedValue(lab);
  const { client } = renderPanel();
  fireEvent.click(await screen.findByRole('button', { name: 'Manage tags' }));
  fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
  fireEvent.change(screen.getByLabelText('Tag description'), { target: { value: 'Lab A' } });

  vi.mocked(listUserTags).mockResolvedValue({
    tags: [{ ...lab, quota_daily_cost: 50, max_concurrent_requests: 8 }],
    currency: 'USD',
  });
  await act(() => client.invalidateQueries({ queryKey: USER_TAGS_QUERY_KEY }));
  await screen.findByText(/≤ 8 concurrent/);
  expect(screen.getByLabelText('Daily quota')).toHaveDisplayValue('50');
  fireEvent.click(screen.getByRole('button', { name: 'Save' }));

  await waitFor(() =>
    expect(updateUserTag).toHaveBeenCalledExactlyOnceWith('lab-a', { description: 'Lab A' }),
  );
});

describe('model limits across tag refetches', () => {
  async function editLab(allowedModels: UserTag['allowed_models']) {
    vi.mocked(listUserTags).mockResolvedValueOnce({
      tags: [{ ...lab, allowed_models: allowedModels }],
      currency: 'USD',
    });
    vi.mocked(listModelVisibility).mockResolvedValue({
      models: [
        {
          model_id: 'model-b',
          baseline_required_role: 'free',
          override_required_role: null,
          effective_required_role: 'free',
          reserved_for: [],
        },
      ],
      applications: [],
    });
    vi.mocked(updateUserTag).mockResolvedValue(lab);
    const { client } = renderPanel();
    fireEvent.click(await screen.findByRole('button', { name: 'Manage tags' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Edit' }));
    return client;
  }

  async function refetch(client: QueryClient, allowedModels: UserTag['allowed_models']) {
    vi.mocked(listUserTags).mockResolvedValue({
      tags: [{ ...lab, allowed_models: allowedModels, quota_daily_cost: 50 }],
      currency: 'USD',
    });
    await act(() => client.invalidateQueries({ queryKey: USER_TAGS_QUERY_KEY }));
    await screen.findByDisplayValue('50');
  }

  it('saves the local selection when another administrator allows every model', async () => {
    const client = await editLab(['model-a']);
    fireEvent.click(await screen.findByLabelText('Allow model-b'));

    await refetch(client, null);
    expect.soft(screen.getByLabelText('Only these models')).toBeChecked();
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(screen.queryByTestId('user-tag-editor')).not.toBeInTheDocument());
    expect(updateUserTag).toHaveBeenCalledExactlyOnceWith('lab-a', {
      allowed_models: ['model-a', 'model-b'],
    });
  });

  it('follows the server again after the checkbox edit is undone', async () => {
    const client = await editLab(['model-a']);
    const model = await screen.findByLabelText('Allow model-b');
    fireEvent.click(model);
    fireEvent.click(model);
    fireEvent.change(screen.getByLabelText('Tag description'), { target: { value: 'Lab A' } });

    await refetch(client, null);
    expect(screen.getByLabelText('Every model the member may use')).toBeChecked();
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() =>
      expect(updateUserTag).toHaveBeenCalledExactlyOnceWith('lab-a', { description: 'Lab A' }),
    );
  });

  it('follows the server again after returning to every model', async () => {
    const client = await editLab(null);
    fireEvent.click(screen.getByLabelText('Only these models'));
    fireEvent.click(await screen.findByLabelText('Allow model-b'));
    fireEvent.click(screen.getByLabelText('Every model the member may use'));

    await refetch(client, ['model-a']);
    expect(screen.getByLabelText('Allow model-a')).toBeChecked();
    expect(screen.getByLabelText('Allow model-b')).not.toBeChecked();
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    expect(updateUserTag).not.toHaveBeenCalled();
  });
});

it.each(['Daily quota', 'Monthly quota', 'Max concurrent requests'])(
  'refuses a %s that is not a number instead of saving no limit',
  async (label) => {
    vi.mocked(listUserTags).mockResolvedValue({
      tags: [{ ...lab, quota_monthly_cost: 20 }],
      currency: 'USD',
    });
    vi.mocked(listModelVisibility).mockResolvedValue({ models: [], applications: [] });
    renderPanel();
    fireEvent.click(await screen.findByRole('button', { name: 'Manage tags' }));
    fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
    typeInto(screen.getByLabelText(label), '5o');
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    expect(await screen.findByText(/^Enter a .*leave it empty for none\.$/)).toBeVisible();
    expect(updateUserTag).not.toHaveBeenCalled();
  },
);

it('warns about quotas saved in a currency the ledger cannot convert', async () => {
  vi.mocked(listUserTags).mockResolvedValue({
    tags: [{ ...lab, amounts_need_review: true }],
    currency: 'USD',
  });
  renderPanel();

  fireEvent.click(await screen.findByRole('button', { name: 'Manage tags' }));
  expect(within(screen.getByTestId('user-tag-lab-a')).getByRole('alert')).toHaveTextContent(
    'allow no spend',
  );
});

it('previews the accounts a changed rule matches before it is saved', async () => {
  vi.mocked(listUserTags).mockResolvedValue({ tags: [unattended], currency: 'USD' });
  vi.mocked(listModelVisibility).mockResolvedValue({ models: [], applications: [] });
  vi.mocked(previewUserTagRule).mockResolvedValue({
    window_hours: 6,
    min_active_hours: 5,
    truncated: false,
    matched: [
      {
        user_id: 'u1',
        email: 'bot@example.test',
        login_name: null,
        phone: null,
        user_name: null,
        status: 'active',
        active_hours: 6,
        member_source: null,
      },
    ],
  });
  renderPanel();

  fireEvent.click(await screen.findByRole('button', { name: 'Manage tags' }));
  fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
  fireEvent.change(screen.getByLabelText('Window hours'), { target: { value: '6' } });
  fireEvent.change(screen.getByLabelText('Active hours'), { target: { value: '5' } });
  fireEvent.click(screen.getByRole('button', { name: 'Preview matches' }));

  expect(await screen.findByText('bot@example.test')).toBeInTheDocument();
  expect(previewUserTagRule).toHaveBeenCalledWith('unattended', {
    windowHours: 6,
    minActiveHours: 5,
  });
});

it('runs a rule now and deletes a tag after confirming', async () => {
  vi.mocked(listUserTags).mockResolvedValue({ tags: [unattended, lab], currency: 'USD' });
  vi.mocked(runUserTagRule).mockResolvedValue({ added: ['u1', 'u2'] });
  vi.mocked(deleteUserTag).mockResolvedValue(undefined);
  renderPanel();

  fireEvent.click(await screen.findByRole('button', { name: 'Manage tags' }));
  fireEvent.click(
    within(screen.getByTestId('user-tag-unattended')).getByRole('button', {
      name: 'Run rule now',
    }),
  );
  await waitFor(() => expect(runUserTagRule).toHaveBeenCalledWith('unattended'));

  const labRow = screen.getByTestId('user-tag-lab-a');
  expect(
    within(labRow).getByText('≤ $5.00/day · ≤ 2 concurrent · only model-a'),
  ).toBeInTheDocument();
  fireEvent.click(within(labRow).getByRole('button', { name: 'Delete' }));
  fireEvent.click(await screen.findByRole('button', { name: 'Delete tag' }));
  await waitFor(() => expect(deleteUserTag).toHaveBeenCalledWith('lab-a'));
});
