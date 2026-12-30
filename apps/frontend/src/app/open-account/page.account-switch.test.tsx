import '@testing-library/jest-dom/vitest';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('next/navigation', () => ({
  useRouter: () => ({ replace: vi.fn(), push: vi.fn() }),
  usePathname: () => window.location.pathname,
  useSearchParams: () => new URLSearchParams(window.location.search),
}));
vi.mock('@/lib/api/auth', () => ({
  openAccount: vi.fn(),
  bindEmail: vi.fn(),
  login: vi.fn(),
  switchAccount: vi.fn(),
  listAccounts: vi.fn(),
  endAgentSession: vi.fn(),
}));
vi.mock('@/lib/api/user', () => ({ getMe: vi.fn(), giveResearchConsent: vi.fn() }));
// The terms step has its own tests; here it only has to come first.
vi.mock('../signup/SignupConsentStep', () => ({
  NO_CONSENT: { accepted: new Set(), termsRead: false },
  acceptsDeploymentTerms: ({ termsRead }: { termsRead: boolean }) => termsRead,
  SignupConsentStep: (props: {
    onProgress: (progress: unknown) => void;
    onContinue: () => void;
  }) => (
    <button
      onClick={() => {
        props.onProgress({ accepted: new Set(), termsRead: true });
        props.onContinue();
      }}
    >
      Accept the terms
    </button>
  ),
}));

import { AuthProvider, useAuth } from '@/components/providers/AuthProvider';
import { SiteConfigProvider } from '@/components/providers/SiteConfigProvider';
import { buildTimeSiteConfig } from '@/config/site-config';
import { bindEmail, listAccounts, login, openAccount, switchAccount } from '@/lib/api/auth';
import { getMe, giveResearchConsent } from '@/lib/api/user';
import OpenAccountPage from './page';

/** The account the browser's session belongs to. */
let current = 'a';
let auth: ReturnType<typeof useAuth>;
const sent = { message: 'sent', email: 'me@example.org', email_verified: false };

function Probe() {
  auth = useAuth();
  return <span>{`Signed in as ${auth.state.user?.id ?? 'nobody'}`}</span>;
}

beforeEach(() => {
  current = 'a';
  vi.mocked(getMe).mockImplementation(
    async () =>
      ({
        id: current,
        email: null,
        login_name: `app-${current}`,
        role: 'free',
        is_admin: false,
      }) as Awaited<ReturnType<typeof getMe>>,
  );
  vi.mocked(listAccounts).mockResolvedValue({
    active_user_id: null,
    accounts: [],
    max_accounts: 5,
  });
  vi.mocked(openAccount).mockResolvedValue('app-b');
  vi.mocked(login).mockImplementation(async () => {
    current = 'b';
    return { user: { id: 'b' } } as Awaited<ReturnType<typeof login>>;
  });
  vi.mocked(switchAccount).mockImplementation(async (id) => {
    current = id;
    return { user: { id } } as Awaited<ReturnType<typeof switchAccount>>;
  });
  vi.mocked(bindEmail).mockResolvedValue(sent);
  window.history.replaceState(null, '', '/open-account?token=one-time');
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

async function openFromAccountA() {
  render(
    <SiteConfigProvider initialConfig={buildTimeSiteConfig}>
      <QueryClientProvider client={new QueryClient()}>
        <AuthProvider>
          <Probe />
          <OpenAccountPage />
        </AuthProvider>
      </QueryClientProvider>
    </SiteConfigProvider>,
  );
  await screen.findByText('Signed in as a');
  fireEvent.click(screen.getByRole('button', { name: 'Accept the terms' }));
  for (const [label, value] of [
    ['Email', 'me@example.org'],
    ['Password', 'Valid1234'],
    ['Confirm Password', 'Valid1234'],
  ]) {
    fireEvent.change(screen.getByLabelText(label), { target: { value } });
  }
  fireEvent.click(screen.getByRole('button', { name: 'Open account' }));
  await screen.findByText('Signed in as b');
}

describe('opening an account in a browser signed in to another one', () => {
  it('waits for the email request, then says where the link went', async () => {
    let finish!: (value: typeof sent) => void;
    vi.mocked(bindEmail).mockReturnValueOnce(new Promise((resolve) => (finish = resolve)));
    await openFromAccountA();
    await waitFor(() => expect(bindEmail).toHaveBeenCalled());

    // The page was built again for the new account while the request runs.
    expect(screen.getByRole('button', { name: 'Open account' })).toBeDisabled();
    await act(async () => finish(sent));

    expect(screen.getByText('Confirm your email')).toBeInTheDocument();
    expect(screen.getByText(/me@example\.org/)).toBeInTheDocument();
  });

  it('keeps the login name and the error, and asks for the password to try again', async () => {
    vi.mocked(bindEmail).mockRejectedValueOnce(new Error('This email cannot be used.'));
    await openFromAccountA();

    expect(await screen.findByText('This email cannot be used.')).toBeInTheDocument();
    expect(screen.getByText(/sign in as app-b/)).toBeInTheDocument();
    expect(screen.getByLabelText('Password')).toHaveValue('');
    expect(screen.queryByLabelText('Confirm Password')).not.toBeInTheDocument();

    fireEvent.change(screen.getByLabelText('Email'), { target: { value: 'two@example.org' } });
    fireEvent.change(screen.getByLabelText('Password'), { target: { value: 'Valid1234' } });
    fireEvent.click(screen.getByRole('button', { name: 'Open account' }));

    expect(await screen.findByText('Confirm your email')).toBeInTheDocument();
    expect(bindEmail).toHaveBeenLastCalledWith({
      email: 'two@example.org',
      password: 'Valid1234',
    });
    expect(openAccount).toHaveBeenCalledTimes(1);
    expect(login).toHaveBeenCalledTimes(1);
  });

  it('still records a research consent whose first request failed', async () => {
    vi.mocked(giveResearchConsent).mockRejectedValueOnce(new Error('Try again.'));
    await openFromAccountA();
    expect(await screen.findByText('Try again.')).toBeInTheDocument();
    expect(bindEmail).not.toHaveBeenCalled();

    fireEvent.change(screen.getByLabelText('Password'), { target: { value: 'Valid1234' } });
    fireEvent.click(screen.getByRole('button', { name: 'Open account' }));

    expect(await screen.findByText('Confirm your email')).toBeInTheDocument();
    expect(giveResearchConsent).toHaveBeenCalledTimes(2);
  });

  it('shows none of it to the account the browser switches to next', async () => {
    await openFromAccountA();
    await screen.findByText('Confirm your email');

    await act(() => auth.switchAccount('c'));

    expect(screen.getByText('Signed in as c')).toBeInTheDocument();
    expect(screen.getByText('This link is invalid or has expired')).toBeInTheDocument();
    expect(screen.queryByText(/me@example\.org/)).not.toBeInTheDocument();
  });
});
