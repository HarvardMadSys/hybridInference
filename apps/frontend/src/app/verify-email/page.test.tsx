// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

// Next's search parameters follow the address, as its router does once the
// page takes the token out.
vi.mock('next/navigation', () => ({
  useRouter: () => ({ replace: vi.fn(), push: vi.fn() }),
  usePathname: () => window.location.pathname,
  useSearchParams: () => new URLSearchParams(window.location.search),
}));
vi.mock('@/lib/api/auth', () => ({
  describeVerificationLink: vi.fn(),
  verifyEmail: vi.fn(),
  resendVerification: vi.fn(),
  confirmEmailBind: vi.fn(),
}));
vi.mock('react-hot-toast', () => ({ default: { success: vi.fn(), error: vi.fn() } }));

// Signed out unless a test signs an account in.
const SIGNED_OUT = { loading: false, isAuthenticated: false, user: null };
const auth = vi.hoisted(() => ({
  state: { loading: false, isAuthenticated: false, user: null } as {
    loading: boolean;
    isAuthenticated: boolean;
    user: { id: string; email: string } | null;
  },
  refreshUser: vi.fn(),
}));
vi.mock('@/components/providers', () => ({ useAuth: () => auth }));

import { confirmEmailBind, describeVerificationLink, verifyEmail } from '@/lib/api/auth';
import { APIError } from '@/lib/utils/errors';
import { rememberAuthNext } from '@/lib/utils/authNext';
import VerifyEmailPage from './page';

const NEXT = '/authorize/key?callback_url=https%3A%2F%2Fagent.example.org%2Fcallback';

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  auth.state = SIGNED_OUT;
  window.history.replaceState(null, '', '/');
  window.localStorage.clear();
});

// What POST /auth/verify-email/preview answers for a sign-up link not yet
// followed: the address it verifies, and that it verified nothing.
const SIGN_UP_LINK = {
  message: 'Verify this address if you signed up with it.',
  email_verified: false,
  email: 'alice@example.org',
};
const ASKED =
  'Someone signed up for an account with alice@example.org. If that was you, verify the ' +
  'address to finish signing up.';

function openSignUpLink(): void {
  vi.mocked(describeVerificationLink).mockResolvedValueOnce(SIGN_UP_LINK);
  vi.mocked(verifyEmail).mockResolvedValueOnce({
    message: 'Email verified successfully!',
    email_verified: true,
  });
  window.history.replaceState(null, '', '/verify-email?token=verify-token');
}

async function pressVerify(): Promise<void> {
  fireEvent.click(await screen.findByRole('button', { name: 'Verify this address' }));
  await screen.findByText('Email verified successfully!');
}

describe('the email verification page', () => {
  it('takes the token out of the address and reads the link with it once', async () => {
    openSignUpLink();
    const { rerender } = render(<VerifyEmailPage />);

    await waitFor(() => expect(window.location.search).toBe(''));
    rerender(<VerifyEmailPage />);

    expect(await screen.findByText(ASKED)).toBeInTheDocument();
    expect(screen.queryByText('This verification link is invalid or has expired.')).toBeNull();
    expect(describeVerificationLink).toHaveBeenCalledTimes(1);
    expect(describeVerificationLink).toHaveBeenCalledWith('verify-token');
  });

  it('verifies a sign-up link only when its reader presses the button', async () => {
    // A mail scanner that runs the page gets this far, and verifies nothing.
    openSignUpLink();

    render(<VerifyEmailPage />);

    const verify = await screen.findByRole('button', { name: 'Verify this address' });
    expect(screen.getByRole('heading', { name: 'Verify This Address?' })).toBeInTheDocument();
    expect(screen.getByText(ASKED)).toBeInTheDocument();
    expect(
      screen.getByText('If it was not you, close this page: the address stays unverified.'),
    ).toBeInTheDocument();
    expect(verifyEmail).not.toHaveBeenCalled();
    expect(screen.queryByRole('link', { name: 'Go to Login' })).toBeNull();

    fireEvent.click(verify);

    expect(await screen.findByText('Email verified successfully!')).toBeInTheDocument();
    expect(verifyEmail).toHaveBeenCalledTimes(1);
    expect(verifyEmail).toHaveBeenCalledWith('verify-token');
    expect(screen.getByRole('heading', { name: 'Email Verified' })).toBeInTheDocument();
  });

  it('asks nothing of a link already followed', async () => {
    vi.mocked(describeVerificationLink).mockResolvedValueOnce({
      message: 'Your email has already been verified. You can log in now.',
      email_verified: true,
    });
    window.history.replaceState(null, '', '/verify-email?token=verify-token');

    render(<VerifyEmailPage />);

    expect(await screen.findByRole('heading', { name: 'Already Verified' })).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Go to Login' })).toHaveAttribute('href', '/login');
    expect(screen.queryByRole('button', { name: 'Verify this address' })).toBeNull();
    expect(verifyEmail).not.toHaveBeenCalled();
  });

  it('shows the refusal of a link pressed too late', async () => {
    openSignUpLink();
    vi.mocked(verifyEmail).mockReset();
    vi.mocked(verifyEmail).mockRejectedValueOnce(
      new APIError('INVALID_TOKEN', 'Invalid verification token.', 400),
    );

    render(<VerifyEmailPage />);
    fireEvent.click(await screen.findByRole('button', { name: 'Verify this address' }));

    expect(
      await screen.findByText('This verification link is invalid or has expired.'),
    ).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Verification Failed' })).toBeInTheDocument();
  });

  it('says so when the link carried no token', async () => {
    window.history.replaceState(null, '', '/verify-email');

    render(<VerifyEmailPage />);

    expect(
      await screen.findByText('This verification link is invalid or has expired.'),
    ).toBeInTheDocument();
    expect(describeVerificationLink).not.toHaveBeenCalled();
    expect(verifyEmail).not.toHaveBeenCalled();
  });
});

describe('going on to where the sign-up was headed', () => {
  it('logs in on the way to the destination this browser kept', async () => {
    rememberAuthNext(NEXT);
    openSignUpLink();

    render(<VerifyEmailPage />);
    await pressVerify();

    expect(await screen.findByRole('link', { name: 'Go to Login' })).toHaveAttribute(
      'href',
      `/login?next=${encodeURIComponent(NEXT)}`,
    );
  });

  it('is a plain login without one', async () => {
    openSignUpLink();

    render(<VerifyEmailPage />);
    await pressVerify();

    expect(await screen.findByRole('link', { name: 'Go to Login' })).toHaveAttribute(
      'href',
      '/login',
    );
  });

  it('carries it from a failed link too', async () => {
    rememberAuthNext(NEXT);
    window.history.replaceState(null, '', '/verify-email');

    render(<VerifyEmailPage />);

    await screen.findByText('This verification link is invalid or has expired.');
    await waitFor(() =>
      expect(screen.getByRole('link', { name: 'Back to Login' })).toHaveAttribute(
        'href',
        `/login?next=${encodeURIComponent(NEXT)}`,
      ),
    );
    expect(screen.getByRole('link', { name: 'Sign Up Again' })).toHaveAttribute(
      'href',
      `/signup?next=${encodeURIComponent(NEXT)}`,
    );
  });
});

// What POST /auth/verify-email/preview answers for a link that adds an address
// to an existing account: it added nothing, and names the account that asked.
const BIND_LINK = {
  message: 'Sign in to the account that asked for this address to add it.',
  email_verified: false,
  bind: {
    email: 'bob@example.org',
    account: { kind: 'email' as const, value: 'mallory@example.org' },
  },
};
const REQUEST =
  'This link adds bob@example.org to the account that signs in with mallory@example.org. ' +
  'That account then signs in with the address, and its password resets are sent there.';

function openBindLink(): void {
  vi.mocked(describeVerificationLink).mockResolvedValueOnce(BIND_LINK);
  window.history.replaceState(null, '', '/verify-email?token=bind-token');
}

describe('a link that adds an address to an existing account', () => {
  it('adds nothing when it opens, and says which account asked', async () => {
    // The address's owner, or a scanner of their mail, signed in to nothing.
    openBindLink();

    render(<VerifyEmailPage />);

    expect(await screen.findByText(REQUEST)).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Add This Address?' })).toBeInTheDocument();
    expect(
      screen.getByText(
        'If it is your account, sign in to it in this browser, then open the link in the email again.',
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Go to Login' })).toHaveAttribute('href', '/login');
    expect(screen.queryByRole('button', { name: 'Add the address to this account' })).toBeNull();
    expect(screen.queryByText('Email Verified')).toBeNull();
    expect(describeVerificationLink).toHaveBeenCalledTimes(1);
    expect(verifyEmail).not.toHaveBeenCalled();
    expect(confirmEmailBind).not.toHaveBeenCalled();
  });

  it('is added only when the signed-in account presses the button', async () => {
    auth.state = {
      loading: false,
      isAuthenticated: true,
      user: { id: 'u-1', email: 'mallory@example.org' },
    };
    vi.mocked(confirmEmailBind).mockResolvedValueOnce({
      message: 'Email address added to your account.',
      email: 'bob@example.org',
      email_verified: true,
    });
    openBindLink();

    render(<VerifyEmailPage />);

    const add = await screen.findByRole('button', { name: 'Add the address to this account' });
    expect(screen.getByText('You are signed in as mallory@example.org.')).toBeInTheDocument();
    expect(confirmEmailBind).not.toHaveBeenCalled();

    fireEvent.click(add);

    expect(await screen.findByText('Email address added to your account.')).toBeInTheDocument();
    expect(confirmEmailBind).toHaveBeenCalledTimes(1);
    expect(confirmEmailBind).toHaveBeenCalledWith('bind-token');
    expect(screen.getByRole('heading', { name: 'Address Added' })).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Go to Account Settings' })).toHaveAttribute(
      'href',
      '/dashboard/settings',
    );
    expect(auth.refreshUser).toHaveBeenCalled();
  });

  it('offers no button to an account that plainly did not ask', async () => {
    // The address's owner, signed in to an account of their own.
    auth.state = {
      loading: false,
      isAuthenticated: true,
      user: { id: 'u-2', email: 'bob@work.example.org' },
    };
    openBindLink();

    render(<VerifyEmailPage />);

    expect(
      await screen.findByText(
        'You are signed in as bob@work.example.org, which is not the account that asked. If ' +
          'that one is yours, sign in to it in this browser, then open the link in the email again.',
      ),
    ).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Add the address to this account' })).toBeNull();
    expect(confirmEmailBind).not.toHaveBeenCalled();
  });

  it('shows the refusal of the gateway, which decides, and adds nothing', async () => {
    // Named by the end of its number, the account that asked cannot be told
    // apart here; the gateway refuses any account but that one.
    auth.state = {
      loading: false,
      isAuthenticated: true,
      user: { id: 'u-2', email: 'bob@work.example.org' },
    };
    const refusal =
      'This link adds the address to another account. Sign in to the account that asked ' +
      'for it, then open the link again.';
    vi.mocked(confirmEmailBind).mockRejectedValueOnce(new APIError('UNKNOWN_ERROR', refusal, 409));
    vi.mocked(describeVerificationLink).mockResolvedValueOnce({
      ...BIND_LINK,
      bind: { email: 'bob@example.org', account: { kind: 'phone', value: '5678' } },
    });
    window.history.replaceState(null, '', '/verify-email?token=bind-token');

    render(<VerifyEmailPage />);
    fireEvent.click(await screen.findByRole('button', { name: 'Add the address to this account' }));

    expect(await screen.findByText(refusal)).toBeInTheDocument();
    expect(confirmEmailBind).toHaveBeenCalledWith('bind-token');
    expect(screen.getByRole('heading', { name: 'Add This Address?' })).toBeInTheDocument();
    expect(screen.queryByText('Address Added')).toBeNull();
  });

  it.each([
    [
      { kind: 'login_name' as const, value: 'admin' },
      'the account that signs in with the username admin',
    ],
    [
      { kind: 'phone' as const, value: '5678' },
      'the account that signs in with the mobile number ending in 5678',
    ],
    [null, 'an existing account'],
  ])('names an account by what it signs in with: %o', async (account, named) => {
    vi.mocked(describeVerificationLink).mockResolvedValueOnce({
      ...BIND_LINK,
      bind: { email: 'bob@example.org', account },
    });
    window.history.replaceState(null, '', '/verify-email?token=bind-token');

    render(<VerifyEmailPage />);

    expect(
      await screen.findByText(new RegExp(`^This link adds bob@example.org to ${named}\\.`)),
    ).toBeInTheDocument();
  });
});
