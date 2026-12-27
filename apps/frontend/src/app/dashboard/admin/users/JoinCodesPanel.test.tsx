import '@testing-library/jest-dom/vitest';
import type { ReactNode } from 'react';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('@/lib/api/admin', () => ({
  createJoinCode: vi.fn(),
  listJoinCodeAccounts: vi.fn(),
  listJoinCodes: vi.fn(),
  listUserTags: vi.fn(),
  revokeJoinCode: vi.fn(),
}));

import {
  createJoinCode,
  listJoinCodeAccounts,
  listJoinCodes,
  listUserTags,
  revokeJoinCode,
  type JoinCode,
} from '@/lib/api/admin';
import { JoinCodesPanel, endOfDay } from './JoinCodesPanel';

const live: JoinCode = {
  id: 'code-1',
  label: 'CS 101',
  tag: 'cs101',
  email_domain: '*.campus.edu',
  max_uses: 40,
  uses: 12,
  expires_at: '2099-05-31T12:00:00Z',
  created_at: '2026-12-27T00:00:00Z',
  created_by: 'u-admin',
  revoked_at: null,
  revoked_by: null,
  status: 'live',
};

const tag = (name: string, quota: number | null) => ({
  name,
  description: '',
  quota_daily_cost: quota,
  quota_monthly_cost: null,
});

beforeEach(() => {
  vi.mocked(listJoinCodes).mockResolvedValue([live]);
  vi.mocked(listUserTags).mockResolvedValue({
    tags: [tag('cs101', 2), tag('open', null)],
    currency: 'USD',
  } as unknown as Awaited<ReturnType<typeof listUserTags>>);
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

function renderPanel() {
  const onShowMembers = vi.fn();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  render(<JoinCodesPanel onShowMembers={onShowMembers} />, { wrapper });
  fireEvent.click(screen.getByRole('button', { name: 'Manage join codes' }));
  return onShowMembers;
}

async function chooseTag(name: string) {
  fireEvent.click(await screen.findByRole('combobox', { name: 'Tag for each account' }));
  fireEvent.click(await screen.findByRole('option', { name: new RegExp(`^${name}`) }));
}

async function fillForm(tagName = 'cs101') {
  fireEvent.click(screen.getByRole('button', { name: 'New join code' }));
  fireEvent.change(screen.getByLabelText('Label'), { target: { value: 'CS 102' } });
  fireEvent.change(screen.getByLabelText('Accounts at most'), { target: { value: '30' } });
  fireEvent.change(screen.getByLabelText('Last day'), { target: { value: '2099-06-01' } });
  await chooseTag(tagName);
}

describe('join codes', () => {
  it('reads nothing until it is opened', () => {
    const client = new QueryClient();
    render(
      <QueryClientProvider client={client}>
        <JoinCodesPanel onShowMembers={vi.fn()} />
      </QueryClientProvider>,
    );
    expect(listJoinCodes).not.toHaveBeenCalled();
  });

  it('shows how far a code is used, and the class', async () => {
    const onShowMembers = renderPanel();
    const row = within(await screen.findByTestId('join-code-code-1'));

    expect(row.getByText('Live')).toBeInTheDocument();
    expect(row.getByText(/12 of 40 used/)).toHaveTextContent('only *.campus.edu');
    fireEvent.click(row.getByRole('button', { name: "Show tag's users" }));
    expect(onShowMembers).toHaveBeenCalledWith('cs101');
  });

  it('makes a code once confirmed and shows it with its link', async () => {
    vi.mocked(createJoinCode).mockResolvedValue({ ...live, id: 'c2', code: 'ABCD-EFGH-JKM2' });
    renderPanel();
    await fillForm();
    fireEvent.click(screen.getByRole('button', { name: 'Make code' }));

    const dialog = within(await screen.findByRole('dialog'));
    expect(dialog.getByText(/up to 30 accounts/)).toBeInTheDocument();
    expect(createJoinCode).not.toHaveBeenCalled();
    fireEvent.change(dialog.getByLabelText('Your password'), { target: { value: 'pw' } });
    fireEvent.click(dialog.getByRole('button', { name: 'Make code' }));

    await waitFor(() =>
      expect(createJoinCode).toHaveBeenCalledWith({
        label: 'CS 102',
        tag: 'cs101',
        max_uses: 30,
        expires_at: endOfDay('2099-06-01').toISOString(),
        password: 'pw',
      }),
    );
    expect(await screen.findByText('ABCD-EFGH-JKM2')).toBeInTheDocument();
    expect(
      screen.getByText(`${window.location.origin}/signup#code=ABCD-EFGH-JKM2`),
    ).toBeInTheDocument();
  });

  it('says what is missing before asking to confirm', async () => {
    renderPanel();
    fireEvent.click(screen.getByRole('button', { name: 'New join code' }));
    fireEvent.click(screen.getByRole('button', { name: 'Make code' }));
    expect(screen.getByRole('alert')).toHaveTextContent('label');
    fireEvent.change(screen.getByLabelText('Label'), { target: { value: 'CS 102' } });
    await chooseTag('cs101');
    fireEvent.change(screen.getByLabelText('Accounts at most'), { target: { value: '5000' } });
    fireEvent.click(screen.getByRole('button', { name: 'Make code' }));
    expect(screen.getByRole('alert')).toHaveTextContent('from 1 to 1000');
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('warns about a tag that holds nobody to a budget', async () => {
    renderPanel();
    await fillForm('open');
    expect(screen.getByText(/sets no spending quota/)).toBeInTheDocument();
  });

  it('revokes a code without a password', async () => {
    vi.mocked(revokeJoinCode).mockResolvedValue({ ...live, status: 'revoked' });
    renderPanel();
    fireEvent.click(await screen.findByRole('button', { name: 'Revoke CS 101' }));
    const dialog = within(await screen.findByRole('dialog'));
    expect(dialog.queryByLabelText(/password/i)).not.toBeInTheDocument();
    fireEvent.click(dialog.getByRole('button', { name: 'Revoke' }));
    await waitFor(() => expect(revokeJoinCode).toHaveBeenCalledWith('code-1'));
  });

  it('lists the accounts a code made', async () => {
    vi.mocked(listJoinCodeAccounts).mockResolvedValue([
      {
        user_id: 'u-1',
        redeemed_at: '2026-12-27T00:00:00Z',
        email: 'ann@cs.campus.edu',
        user_name: 'Ann',
        status: 'active',
        email_verified: false,
      },
    ]);
    renderPanel();
    fireEvent.click(await screen.findByRole('button', { name: 'Accounts' }));
    expect(await screen.findByText('ann@cs.campus.edu')).toBeInTheDocument();
    expect(screen.getByText('address not verified')).toBeInTheDocument();
  });
});
