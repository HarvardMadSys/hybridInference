import '@testing-library/jest-dom/vitest';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { useState } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('next/navigation', () => ({
  useRouter: () => ({ replace: vi.fn(), push: vi.fn() }),
  usePathname: () => window.location.pathname,
  useSearchParams: () => new URLSearchParams(window.location.search),
}));
const api = vi.hoisted(() => ({
  openAccount: vi.fn(),
  bindEmail: vi.fn(),
  login: vi.fn(),
  listAccounts: vi.fn(),
  endAgentSession: vi.fn(),
  getMe: vi.fn(),
  giveResearchConsent: vi.fn(),
}));
vi.mock('@/lib/api/auth', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api/auth')>()),
  openAccount: api.openAccount,
  bindEmail: api.bindEmail,
  login: api.login,
  listAccounts: api.listAccounts,
  endAgentSession: api.endAgentSession,
}));
vi.mock('@/lib/api/user', () => ({
  getMe: api.getMe,
  giveResearchConsent: api.giveResearchConsent,
}));
// The terms step has its own tests; here it only has to come first.
vi.mock('../signup/SignupConsentStep', () => ({
  NO_CONSENT: { accepted: new Set(), termsRead: false },
  acceptsDeploymentTerms: () => false,
  SignupConsentStep: ({ onContinue }: { onContinue: () => void }) => (
    <button onClick={onContinue}>Accept the terms</button>
  ),
}));

import { AuthProvider, useAuth } from '@/components/providers/AuthProvider';
import { SiteConfigProvider } from '@/components/providers/SiteConfigProvider';
import { buildTimeSiteConfig } from '@/config/site-config';
import { APIError } from '@/lib/utils/errors';
import OpenAccountPage from './page';

const me = (id: string) => ({ id, email: null, login_name: id, role: 'free', is_admin: false });

function Session() {
  return <output aria-label="Account">{useAuth().state.user?.id ?? 'nobody'}</output>;
}

/** What another page keeps for the account it was drawn for. */
function AccountPage() {
  const [owner] = useState(useAuth().state.user?.id ?? 'nobody');
  return <p>Page of {owner}</p>;
}

function session(page: React.ReactNode) {
  return (
    <SiteConfigProvider initialConfig={buildTimeSiteConfig}>
      <QueryClientProvider client={new QueryClient()}>
        <AuthProvider>
          <Session />
          {page}
        </AuthProvider>
      </QueryClientProvider>
    </SiteConfigProvider>
  );
}

/** Signed in as someone else, take the link's account over up to the last request. */
async function openWhileSignedIn() {
  const { rerender } = render(session(<OpenAccountPage />));
  await waitFor(() => expect(screen.getByLabelText('Account')).toHaveTextContent('old-user'));
  fireEvent.click(screen.getByRole('button', { name: 'Accept the terms' }));
  for (const [label, value] of [
    ['Email', 'me@example.org'],
    ['Password', 'Valid1234'],
    ['Confirm Password', 'Valid1234'],
  ]) {
    fireEvent.change(screen.getByLabelText(label), { target: { value } });
  }
  fireEvent.click(screen.getByRole('button', { name: 'Open account' }));
  return rerender;
}

beforeEach(() => {
  api.openAccount.mockResolvedValue('app-1');
  api.listAccounts.mockResolvedValue({ active_user_id: null, accounts: [], max_accounts: 5 });
  api.getMe.mockResolvedValue(me('old-user'));
  api.login.mockImplementation(async () => {
    api.getMe.mockResolvedValue(me('app-1'));
    return { user: { id: 'app-1' } };
  });
  api.bindEmail.mockResolvedValue({ message: 'sent', email: '', email_verified: false });
  window.history.replaceState(null, '', '/open-account?token=one-time');
});

afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

describe('opening an account in a browser signed in to another', () => {
  it('goes on to the end as the new account', async () => {
    await openWhileSignedIn();

    expect(await screen.findByText('Confirm your email')).toBeInTheDocument();
    expect(screen.getByLabelText('Account')).toHaveTextContent('app-1');
  });

  it('still names the login when the new profile cannot be read', async () => {
    api.login.mockImplementation(async () => {
      api.getMe.mockRejectedValue(new APIError('UNKNOWN_ERROR', 'busy', 503));
      return { user: { id: 'app-1' } };
    });
    api.bindEmail.mockRejectedValue(new Error('This email cannot be used.'));
    await openWhileSignedIn();

    expect(await screen.findByText(/sign in as app-1/)).toBeInTheDocument();
    expect(screen.getByLabelText('Account')).toHaveTextContent('nobody');
  });

  it('gives no other page the new account with the state of the old one', async () => {
    let signIn = () => {};
    api.login.mockImplementation(
      () =>
        new Promise((resolve) => {
          signIn = () => {
            api.getMe.mockResolvedValue(me('app-1'));
            resolve({ user: { id: 'app-1' } });
          };
        }),
    );
    const rerender = await openWhileSignedIn();
    await waitFor(() => expect(api.login).toHaveBeenCalled());

    // Left for another page while the sign-in was under way.
    window.history.pushState(null, '', '/dashboard');
    rerender(session(<AccountPage />));
    expect(screen.getByText('Page of old-user')).toBeInTheDocument();
    signIn();

    expect(await screen.findByText('Page of app-1')).toBeInTheDocument();
  });
});
