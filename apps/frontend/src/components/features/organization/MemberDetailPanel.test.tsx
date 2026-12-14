// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { LocaleProvider } from '@/components/providers/LocaleProvider';
import type { MemberDetail, OrganizationMember } from '@/lib/api/organization';
import catalog from '@/lib/i18n/messages/zh-CN.json';

// The chart is loaded with next/dynamic; jsdom cannot lay out recharts anyway.
// `data-values` is each value as the chart writes it in its tooltip, and
// `data-ticks` as it writes it on its axis.
vi.mock('next/dynamic', () => ({
  default:
    () =>
    (props: {
      points: Array<{ label: string; value: number }>;
      formatValue: (value: number) => string;
      formatTick?: (value: number) => string;
    }) => (
      <div
        data-testid="chart"
        data-values={props.points.map((point) => props.formatValue(point.value)).join(' ')}
        data-ticks={props.points
          .map((point) => (props.formatTick ?? props.formatValue)(point.value))
          .join(' ')}
      >
        {props.points.map((point) => `${point.label}=${point.value}`).join(' ')}
      </div>
    ),
}));

const state = vi.hoisted(() => ({ member: vi.fn(), refetch: vi.fn() }));
vi.mock('@/lib/hooks', () => ({
  useOrganizationMember: (userId: string, period: string) => state.member(userId, period),
}));

import { MemberDetailPanel } from './MemberDetailPanel';

const LEI: OrganizationMember = {
  user_id: 'u-lei',
  email: 'lei.wang@example.edu',
  user_name: 'Lei Wang',
  role: 'member',
  status: 'active',
  removed: false,
  joined_at: '2026-10-09T12:00:00Z',
  last_login_at: null,
  last_request_at: '2026-11-18T11:33:00Z',
  requests: 982,
  total_tokens: 3_420_000,
  cost_usd: 24.46,
  spent_month_usd: 76.7,
  spent_today_usd: 3.2,
  spent_7d_usd: 24.46,
  spent_alltime_usd: 310.05,
  monthly_limit_usd: 130,
  monthly_limit_source: 'member',
  protected: false,
  spend_days: [],
};

const DETAIL: MemberDetail = {
  member: LEI,
  account: { has_key: true, two_factor_enabled: false, email_verified: true },
  projects: [
    {
      id: 'p-default',
      name: 'Default',
      is_default: true,
      created_at: '2026-10-09T12:00:00Z',
      spent_today_usd: 0,
      spent_month_usd: 0,
    },
    {
      id: 'p-thesis',
      name: 'Thesis',
      is_default: false,
      created_at: '2026-10-10T12:00:00Z',
      spent_today_usd: 3.2,
      spent_month_usd: 76.7,
    },
  ],
  keys: [
    {
      id: 41,
      name: 'laptop',
      status: 'active',
      project_id: 'p-thesis',
      project_name: 'Thesis',
      created_at: '2026-10-10T12:00:00Z',
      last_used_at: '2026-11-18T11:33:00Z',
      spent_today_usd: 3.2,
      spent_month_usd: 70,
    },
    {
      id: 42,
      name: null,
      status: 'revoked',
      project_id: 'p-thesis',
      project_name: 'Thesis',
      created_at: '2026-10-11T12:00:00Z',
      last_used_at: null,
      spent_today_usd: 0,
      spent_month_usd: 6.7,
    },
  ],
  disabled_models: ['glm-4.6'],
  platform_disabled_models: ['big-model'],
  days: [
    {
      bucket: '2026-11-16T00:00:00Z',
      cost_usd: 3.5,
      requests: 120,
      total_tokens: 400_000,
      members_with_requests: 1,
    },
    {
      bucket: '2026-11-17T00:00:00Z',
      cost_usd: 4.25,
      requests: 150,
      total_tokens: 500_000,
      members_with_requests: 1,
    },
  ],
  models: [
    {
      model_id: 'glm-4.6',
      requests: 600,
      errors: 4,
      prompt_tokens: 1,
      completion_tokens: 1,
      cost_usd: 14.2,
      cached_tokens: 0,
      total_tokens: 2,
    },
    {
      model_id: 'deepseek-v3.2',
      requests: 382,
      errors: 1,
      prompt_tokens: 1,
      completion_tokens: 1,
      cost_usd: 10.26,
      cached_tokens: 0,
      total_tokens: 2,
    },
  ],
  requests: [
    {
      id: 7,
      timestamp: '2026-11-18T11:33:00Z',
      user_id: 'u-lei',
      email: 'lei.wang@example.edu',
      project_name: 'Thesis',
      key_name: 'laptop',
      model_id: 'glm-4.6',
      status_code: 200,
      prompt_tokens: 1820,
      completion_tokens: 412,
      cost_usd: 0.0123,
    },
    {
      id: 6,
      timestamp: '2026-11-18T11:30:00Z',
      user_id: 'u-lei',
      email: 'lei.wang@example.edu',
      project_name: null,
      key_name: null,
      model_id: 'deepseek-v3.2',
      status_code: 429,
      prompt_tokens: 0,
      completion_tokens: 0,
      cost_usd: 0,
    },
  ],
};

function answer(data: MemberDetail | undefined, more: Record<string, unknown> = {}) {
  state.member.mockReturnValue({
    data,
    error: null,
    isLoading: false,
    refetch: state.refetch,
    ...more,
  });
}

/** One fact of the member: the cell with its name and its value. */
function fact(label: string): HTMLElement {
  return screen.getByText(label, { selector: 'dt' }).parentElement as HTMLElement;
}

function card(label: string): HTMLElement {
  return screen.getByText(label).closest('div') as HTMLElement;
}

beforeEach(() => {
  state.member.mockReset();
  state.refetch.mockReset();
});
afterEach(cleanup);

describe('one member, opened in place', () => {
  it.each([
    ['default', 40, 'Default limit of the organization', '$76.70/ $40.00'],
    ['platform', 10, "Platform administrator's limit", '$76.70/ $10.00'],
    ['none', null, 'No monthly limit', '$76.70'],
  ] as const)('says whose limit it is: %s', (source, limit, note, figure) => {
    const member = { ...LEI, monthly_limit_source: source, monthly_limit_usd: limit };
    answer({ ...DETAIL, member });

    render(<MemberDetailPanel member={member} period="7d" onAction={vi.fn()} />);

    expect(card('This month')).toHaveTextContent(note);
    expect(card('This month')).toHaveTextContent(figure);
    if (limit === null) expect(card('This month')).not.toHaveTextContent('/');
  });

  it('hands the chosen action to the page, with the member as it was just read', () => {
    const fresh = { ...LEI, monthly_limit_usd: 150 };
    answer({ ...DETAIL, member: fresh });
    const onAction = vi.fn();

    render(<MemberDetailPanel member={LEI} period="7d" onAction={onAction} />);
    fireEvent.click(screen.getByRole('button', { name: 'Set monthly limit' }));
    fireEvent.click(screen.getByRole('button', { name: 'Remove from organization' }));

    expect(onAction).toHaveBeenNthCalledWith(1, { mode: 'limit', member: fresh });
    expect(onAction).toHaveBeenNthCalledWith(2, { mode: 'remove', member: fresh });
    expect(screen.queryByRole('button', { name: 'Restore member' })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Models' }));
    expect(onAction).toHaveBeenLastCalledWith({ mode: 'models', member: fresh });
  });

  it('says what the account does not have', () => {
    answer({
      ...DETAIL,
      account: { has_key: false, two_factor_enabled: true, email_verified: false },
    });

    render(<MemberDetailPanel member={LEI} period="30d" onAction={vi.fn()} />);

    expect(fact('API key')).toHaveTextContent('None');
    expect(fact('Two-factor')).toHaveTextContent('On');
    expect(fact('Email')).toHaveTextContent('Not verified');
  });

  it('says in the words of the reader that a key is suspended, as for a revoked one', () => {
    const keys = DETAIL.keys ?? [];
    answer({
      ...DETAIL,
      keys: [
        { ...keys[0], status: 'suspended' },
        { ...keys[1], status: 'revoked' },
      ],
    });

    render(
      <LocaleProvider locale="zh-CN" catalog={catalog} moduleLocale="">
        <MemberDetailPanel member={LEI} period="30d" onAction={vi.fn()} />
      </LocaleProvider>,
    );

    const keysShown = screen.getAllByRole('region').map((region) => region.textContent ?? '');
    const text = keysShown.join(' ');
    expect(text).toContain('已停用');
    expect(text).toContain('已吊销');
    expect(text).not.toContain('suspended');
  });

  it('lists the projects and the keys by name, with what each spent, and no key value', () => {
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(new Date('2026-11-18T12:00:00Z'));
    answer(DETAIL);

    const { container } = render(
      <MemberDetailPanel member={LEI} period="30d" onAction={vi.fn()} />,
    );

    const thesis = screen.getByRole('region', { name: 'Thesis' });
    expect(thesis).toHaveTextContent('$76.70 this month');
    expect(thesis).toHaveTextContent('laptop$70.00 this month · last used 27 min ago');
    // A key without a name, revoked and never used.
    expect(thesis).toHaveTextContent('Unnamed keyrevoked$6.70 this month · never used');
    expect(
      within(screen.getByRole('region', { name: 'Default' })).getByText('No keys.'),
    ).toBeInTheDocument();
    // The gateway sends no value and no prefix of a key, and the list has no place for one.
    expect(container.querySelector('code')).toBeNull();
    vi.useRealTimers();
  });

  it('offers to revoke an active key, and hands the key to the page', () => {
    answer(DETAIL);
    const onAction = vi.fn();

    render(<MemberDetailPanel member={LEI} period="30d" onAction={onAction} />);

    // Only the active key: a revoked key stays revoked.
    expect(screen.getAllByRole('button', { name: /^Revoke / })).toHaveLength(1);
    fireEvent.click(screen.getByRole('button', { name: 'Revoke laptop' }));

    expect(onAction).toHaveBeenCalledWith({
      mode: 'revoke-key',
      member: LEI,
      apiKey: DETAIL.keys?.[0],
    });
  });

  it('lists a model once when the organization and the platform administrator both disabled it', () => {
    answer({ ...DETAIL, disabled_models: ['glm-4.6'], platform_disabled_models: ['glm-4.6'] });

    render(<MemberDetailPanel member={LEI} period="30d" onAction={vi.fn()} />);

    const models = screen.getByRole('region', { name: 'Disabled models' });
    expect(
      within(models)
        .getAllByRole('listitem')
        .map((item) => item.textContent),
    ).toEqual(['glm-4.6disabled by the platform administrator']);
  });

  it('offers to restore a member that the organization removed', () => {
    const removed = { ...LEI, status: 'suspended', removed: true };
    answer({ ...DETAIL, member: removed });
    const onAction = vi.fn();

    render(<MemberDetailPanel member={removed} period="7d" onAction={onAction} />);
    fireEvent.click(screen.getByRole('button', { name: 'Restore member' }));

    expect(onAction).toHaveBeenCalledWith({ mode: 'restore', member: removed });
    // Removed by the organization, which is not the same as suspended by the platform.
    expect(screen.getByText('Removed')).toBeInTheDocument();
    expect(screen.queryByText('Suspended')).not.toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: 'Remove from organization' }),
    ).not.toBeInTheDocument();
  });

  it('says who can make an account active again when the platform suspended it', () => {
    const suspended = { ...LEI, status: 'suspended', removed: false };
    answer({ ...DETAIL, member: suspended });

    render(<MemberDetailPanel member={suspended} period="7d" onAction={vi.fn()} />);

    expect(
      screen.getByText(
        'The platform administrator suspended this account, and only the platform administrator can make it active again.',
      ),
    ).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Restore member' })).not.toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: 'Remove from organization' }),
    ).not.toBeInTheDocument();
  });

  it('gives no control over the keys or the models of an administrator', () => {
    const admin = { ...LEI, role: 'admin' as const, protected: true };
    answer({ ...DETAIL, member: admin });

    render(<MemberDetailPanel member={admin} period="30d" onAction={vi.fn()} />);

    expect(screen.queryByRole('button', { name: 'Models' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^Revoke / })).not.toBeInTheDocument();
    // The keys are still listed, by name.
    expect(screen.getByRole('region', { name: 'Thesis' })).toHaveTextContent('laptop');
  });

  it('gives no action on a member that is the platform administrator’s, and says who has them', () => {
    const member = { ...LEI, protected: true };
    answer({ ...DETAIL, member });

    render(<MemberDetailPanel member={member} period="7d" onAction={vi.fn()} />);

    // The gateway refuses each of them for this account, so none is offered.
    expect(screen.queryByRole('button', { name: 'Set monthly limit' })).not.toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: 'Remove from organization' }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByText(
        'The platform administrator sets the limit and the models of this account, revokes its API keys and removes it.',
      ),
    ).toBeInTheDocument();
  });

  it('shows the figures of the row at once while the details load', () => {
    answer(undefined, { isLoading: true });

    render(<MemberDetailPanel member={LEI} period="7d" onAction={vi.fn()} />);

    expect(card('Today')).toHaveTextContent('$3.20');
    expect(screen.getByRole('button', { name: 'Set monthly limit' })).toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveTextContent('Loading...');
    expect(screen.queryByRole('region', { name: 'Recent requests' })).not.toBeInTheDocument();
    // What the row has is there at once; what the account has comes with the details.
    expect(fact('Joined')).toHaveTextContent('Oct 9, 2026');
    expect(fact('API key')).toHaveTextContent('—');
  });

  it('offers to try again when the details cannot be read', () => {
    answer(undefined, { error: new Error('The gateway is not reachable.') });

    render(<MemberDetailPanel member={LEI} period="7d" onAction={vi.fn()} />);

    expect(screen.getByRole('alert')).toHaveTextContent('The gateway is not reachable.');
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(state.refetch).toHaveBeenCalledTimes(1);
  });
});
