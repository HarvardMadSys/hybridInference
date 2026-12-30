import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('next/navigation', () => ({
  useRouter: () => ({ replace: vi.fn(), push: vi.fn() }),
  usePathname: () => window.location.pathname,
  useSearchParams: () => new URLSearchParams(window.location.search),
}));
vi.mock('@/lib/api/auth', () => ({ openAccount: vi.fn(), bindEmail: vi.fn() }));
const login = vi.hoisted(() => vi.fn());
vi.mock('@/components/providers/AuthProvider', () => ({
  useAuth: () => ({ login, state: { user: null } }),
}));
vi.mock('@/lib/api/user', () => ({ giveResearchConsent: vi.fn() }));
// The terms step has its own tests; here it only has to come first.
vi.mock('../signup/SignupConsentStep', () => ({
  NO_CONSENT: { accepted: new Set(), termsRead: false },
  acceptsDeploymentTerms: () => consents,
  SignupConsentStep: ({ onContinue }: { onContinue: () => void }) => (
    <button onClick={onContinue}>Accept the terms</button>
  ),
}));

import { bindEmail, openAccount } from '@/lib/api/auth';
import { giveResearchConsent } from '@/lib/api/user';
import OpenAccountPage from './page';

let consents = false;

beforeEach(() => {
  consents = false;
  vi.mocked(openAccount).mockResolvedValue('app-1');
  login.mockResolvedValue(undefined);
  vi.mocked(bindEmail).mockResolvedValue({
    message: 'sent',
    email: 'me@example.org',
    email_verified: false,
  });
  window.history.replaceState(null, '', '/open-account?token=one-time');
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

function fillIn() {
  render(<OpenAccountPage />);
  fireEvent.click(screen.getByRole('button', { name: 'Accept the terms' }));
  for (const [label, value] of [
    ['Email', 'me@example.org'],
    ['Password', 'Valid1234'],
    ['Confirm Password', 'Valid1234'],
  ]) {
    fireEvent.change(screen.getByLabelText(label), { target: { value } });
  }
  fireEvent.click(screen.getByRole('button', { name: 'Open account' }));
}

describe('opening an account an application made', () => {
  it('sets the password, signs in and sends the email its link', async () => {
    fillIn();

    expect(await screen.findByText('Confirm your email')).toBeInTheDocument();
    expect(openAccount).toHaveBeenCalledWith('one-time', 'Valid1234');
    expect(login).toHaveBeenCalledWith('app-1', 'Valid1234');
    expect(giveResearchConsent).not.toHaveBeenCalled();
    expect(bindEmail).toHaveBeenCalledWith({ email: 'me@example.org', password: 'Valid1234' });
    expect(window.location.search).toBe('');
    expect(screen.getByRole('link', { name: 'Go to the dashboard' })).toHaveAttribute(
      'href',
      '/dashboard',
    );
  });

  it('asks only for another email when the first is refused', async () => {
    vi.mocked(bindEmail).mockRejectedValueOnce(new Error('This email cannot be used.'));
    fillIn();

    expect(await screen.findByText(/sign in as app-1/)).toBeInTheDocument();
    expect(screen.queryByLabelText('Password')).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('Email'), { target: { value: 'two@example.org' } });
    fireEvent.click(screen.getByRole('button', { name: 'Open account' }));

    expect(await screen.findByText('Confirm your email')).toBeInTheDocument();
    expect(openAccount).toHaveBeenCalledTimes(1);
    expect(login).toHaveBeenCalledTimes(1);
    expect(bindEmail).toHaveBeenLastCalledWith({
      email: 'two@example.org',
      password: 'Valid1234',
    });
  });

  it('says the name to sign in with when this browser cannot sign in', async () => {
    login.mockRejectedValueOnce(new Error('This browser holds its five accounts.'));
    fillIn();

    expect(await screen.findByText(/sign in as app-1/)).toBeInTheDocument();
    expect(bindEmail).not.toHaveBeenCalled();
  });

  it('records the research consent the terms step took', async () => {
    consents = true;
    fillIn();
    await waitFor(() => expect(giveResearchConsent).toHaveBeenCalledTimes(1));
  });

  it('sends a visitor without a token back to the application', () => {
    window.history.replaceState(null, '', '/open-account');
    render(<OpenAccountPage />);
    expect(screen.getByText('This link is invalid or has expired')).toBeInTheDocument();
  });
});
