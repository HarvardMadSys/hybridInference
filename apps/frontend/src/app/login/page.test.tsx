// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import LoginPage from './page';
import toast from 'react-hot-toast';
import { SiteConfigProvider } from '@/components/providers/SiteConfigProvider';
import { buildTimeSiteConfig } from '@/config/site-config';
import { APIError } from '@/lib/utils/errors';
import { AuthAppearanceProvider } from '@/site-ui/appearance';
import type { AuthAppearance } from '@/site-ui/contract';

let authState = {
  loading: false,
  isAuthenticated: true,
  user: null as { id: string; email: string | null; role: string; is_admin?: boolean } | null,
};

let query = new URLSearchParams();

const replaceMock = vi.fn();
const pushMock = vi.fn();
const loginMock = vi.fn();
const phoneLoginMock = vi.fn();
const switchAccountMock = vi.fn();
const removeAccountMock = vi.fn();
const completeExternalSignInMock = vi.fn();
const refreshUserMock = vi.fn();
let accountsState: Array<{
  id: string;
  email: string | null;
  login_name?: string | null;
  user_name?: string | null;
  role: string;
  active: boolean;
  signed_in: boolean;
  sso_provider?: { id: string; name: string } | null;
}> = [];

vi.mock('@/components/providers', () => ({
  useAuth: () => ({
    state: authState,
    login: loginMock,
    loginPhone: phoneLoginMock,
    completeExternalSignIn: completeExternalSignInMock,
    accounts: accountsState,
    switchAccount: switchAccountMock,
    removeAccount: removeAccountMock,
    refreshUser: refreshUserMock,
  }),
}));

// The requests single sign-on makes; what reads a code or builds an address
// stays real.
const sso = vi.hoisted(() => ({
  discoverSso: vi.fn(),
  getPendingSsoLink: vi.fn(),
  confirmSsoLink: vi.fn(),
  cancelSsoLink: vi.fn(),
}));
vi.mock('@/lib/api/sso', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api/sso')>()),
  ...sso,
}));

// jsdom's location cannot be watched; the page leaves through this.
const navigateToMock = vi.hoisted(() => vi.fn());
vi.mock('@/lib/utils/navigation', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/utils/navigation')>()),
  navigateTo: navigateToMock,
}));

vi.mock('next/navigation', () => ({
  useRouter: () => ({ replace: replaceMock, push: pushMock }),
  useSearchParams: () => query,
}));

vi.mock('react-hot-toast', () => ({
  default: { success: vi.fn(), error: vi.fn() },
}));

beforeEach(() => {
  vi.clearAllMocks();
  // The profile is read again unless a test says that the read fails.
  refreshUserMock.mockReset().mockResolvedValue(true);
  authState = {
    loading: false,
    isAuthenticated: true,
    user: { id: 'user_1', email: 'murphy@example.test', role: 'pro' },
  };
  query = new URLSearchParams();
  accountsState = [];
});

afterEach(() => {
  cleanup();
});

// The already-signed-in redirect is the leg of the ?next= round-trip that runs
// without any form interaction, so it pins the contract for both legs: where
// login sends the user afterwards.
describe('the ?next= round-trip', () => {
  it('returns a signed-in visitor to the internal path it came from', () => {
    query = new URLSearchParams({
      next: '/authorize?client_id=cloud-agent&code_challenge=x',
    });
    render(<LoginPage />);

    expect(replaceMock).toHaveBeenCalledWith('/authorize?client_id=cloud-agent&code_challenge=x');
  });

  it('falls back to the dashboard without a next', () => {
    render(<LoginPage />);

    expect(replaceMock).toHaveBeenCalledWith('/dashboard');
  });

  it.each([
    'https://evil.test/phish',
    '//evil.test/phish',
    '/\\evil.test/phish',
    // The URL parser strips \n before parsing, so this is //evil.test to the
    // browser. Arrives decoded from ?next=/%0A/evil.test/phish.
    '/\n/evil.test/phish',
  ])('never follows an off-site next (%j)', (next) => {
    query = new URLSearchParams({ next });
    render(<LoginPage />);

    expect(replaceMock).toHaveBeenCalledWith('/dashboard');
  });
});

describe('signup navigation', () => {
  it('keeps the email login route as the default', async () => {
    authState.isAuthenticated = false;
    loginMock.mockResolvedValueOnce(undefined);
    render(<LoginPage />);
    expect(screen.queryByRole('button', { name: 'SMS code login' })).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('Email or login name'), {
      target: { value: 'email@example.test' },
    });
    fireEvent.change(screen.getByLabelText('Password'), { target: { value: 'password' } });
    fireEvent.click(screen.getByRole('button', { name: 'Log In' }));
    await waitFor(() => expect(loginMock).toHaveBeenCalledWith('email@example.test', 'password'));
    expect(phoneLoginMock).not.toHaveBeenCalled();
  });

  it('logs in by phone through the auth provider and returns to the requested internal page', async () => {
    authState.isAuthenticated = false;
    query = new URLSearchParams({ next: '/authorize?client_id=cloud-agent' });
    phoneLoginMock.mockResolvedValueOnce(undefined);
    render(
      <SiteConfigProvider
        initialConfig={{
          ...buildTimeSiteConfig,
          features: { ...buildTimeSiteConfig.features, phoneAuth: true },
        }}
      >
        <LoginPage />
      </SiteConfigProvider>,
    );
    fireEvent.click(screen.getByRole('button', { name: 'SMS code login' }));
    expect(screen.queryByLabelText('Email or login name')).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('Mobile number'), { target: { value: '13812345678' } });
    fireEvent.change(screen.getByLabelText('Verification code'), { target: { value: '123456' } });
    fireEvent.click(screen.getByRole('button', { name: 'Log In' }));
    await waitFor(() => expect(phoneLoginMock).toHaveBeenCalledWith('13812345678', '123456'));
    await waitFor(() => expect(pushMock).toHaveBeenCalledWith('/authorize?client_id=cloud-agent'));
    expect(loginMock).not.toHaveBeenCalled();
  });
  it('offers exactly one signup entry', () => {
    // One, not two. The frame is chosen by the Site UI (see
    // `src/site-ui/`), and both the console's card and a module's frame are
    // handed `topbar`; a frame that also rendered its own copy would make this
    // two links, which is the regression this pins.
    authState.isAuthenticated = false;
    render(
      <SiteConfigProvider
        initialConfig={{
          ...buildTimeSiteConfig,
          branding: { ...buildTimeSiteConfig.branding },
        }}
      >
        <LoginPage />
      </SiteConfigProvider>,
    );
    expect(screen.getAllByRole('link', { name: 'Sign Up' })).toHaveLength(1);
  });

  it('carries next to signup, so a new account comes back to it', () => {
    authState.isAuthenticated = false;
    const next =
      '/authorize/key?callback_url=https%3A%2F%2Fagent.example.org%2Fcb&code_challenge=x';
    query = new URLSearchParams({ next });
    render(<LoginPage />);

    expect(screen.getByRole('link', { name: 'Sign Up' })).toHaveAttribute(
      'href',
      `/signup?next=${encodeURIComponent(next)}`,
    );
  });

  it.each([
    ['no next', {}],
    ['an off-site next', { next: '//evil.test/phish' }],
  ])('keeps the signup link bare with %s', (_name, params) => {
    authState.isAuthenticated = false;
    query = new URLSearchParams(params as Record<string, string>);
    render(<LoginPage />);

    expect(screen.getByRole('link', { name: 'Sign Up' })).toHaveAttribute('href', '/signup');
  });

  it('keeps next for the verification page when the account must verify first', async () => {
    authState.isAuthenticated = false;
    window.localStorage.clear();
    const next = '/authorize/key?callback_url=https%3A%2F%2Fagent.example.org%2Fcb';
    query = new URLSearchParams({ next });
    loginMock.mockRejectedValueOnce(
      new APIError(
        'EMAIL_NOT_VERIFIED',
        'Email not verified. Please check your email for the verification link.',
        403,
      ),
    );
    render(<LoginPage />);

    fireEvent.change(screen.getByLabelText('Email or login name'), {
      target: { value: 'new@example.test' },
    });
    fireEvent.change(screen.getByLabelText('Password'), { target: { value: 'password' } });
    fireEvent.click(screen.getByRole('button', { name: 'Log In' }));

    await screen.findByText("Didn't get the verification email?");
    expect(JSON.parse(window.localStorage.getItem('hybridinference-auth-next') ?? '{}')).toEqual(
      expect.objectContaining({ path: next }),
    );
    window.localStorage.clear();
  });

  it('does not advertise signup when registration is closed', () => {
    authState.isAuthenticated = false;
    render(
      <SiteConfigProvider
        initialConfig={{
          ...buildTimeSiteConfig,
          branding: {
            ...buildTimeSiteConfig.branding,
          },
          features: { ...buildTimeSiteConfig.features, publicSignup: false },
        }}
      >
        <LoginPage />
      </SiteConfigProvider>,
    );
    expect(screen.queryByRole('link', { name: 'Sign Up' })).not.toBeInTheDocument();
  });
});

describe('email or login name', () => {
  function signIn(identifier: string, password = 'pw') {
    fireEvent.change(screen.getByLabelText('Email or login name'), {
      target: { value: identifier },
    });
    fireEvent.change(screen.getByLabelText('Password'), { target: { value: password } });
    fireEvent.click(screen.getByRole('button', { name: 'Log In' }));
  }

  beforeEach(() => {
    authState.isAuthenticated = false;
    authState.user = null;
    loginMock.mockReset().mockResolvedValue(undefined);
  });

  it('is one text field, not an email field', () => {
    render(<LoginPage />);

    const field = screen.getByLabelText('Email or login name');
    expect(field).toHaveAttribute('type', 'text');
    expect(field).toHaveAttribute('autocomplete', 'username');
  });

  it('signs in with the login name of an account that has no email', async () => {
    render(<LoginPage />);

    signIn('  Admin.ops ');

    // Trimmed, and sent in the request's `email` field by the controller.
    await waitFor(() => expect(loginMock).toHaveBeenCalledWith('Admin.ops', 'pw'));
  });

  it('still signs in with an email address', async () => {
    render(<LoginPage />);

    signIn('user@example.test');

    await waitFor(() => expect(loginMock).toHaveBeenCalledWith('user@example.test', 'pw'));
  });

  it.each([
    ['not-an-email@', 'Please enter a valid email address'],
    ['x', 'Please enter a valid email address or login name'],
    ['has space', 'Please enter a valid email address or login name'],
    ['', 'Please enter your email or login name'],
  ])('refuses %j', async (identifier, message) => {
    render(<LoginPage />);

    signIn(identifier);

    expect(await screen.findByText(message)).toBeInTheDocument();
    expect(loginMock).not.toHaveBeenCalled();
  });

  it('shows failed login errors inline without duplicating them as a toast', async () => {
    loginMock.mockRejectedValueOnce(new Error('Invalid credentials'));
    render(<LoginPage />);

    signIn('user@example.test', 'wrong');

    expect(await screen.findByText('Invalid credentials')).toBeInTheDocument();
    expect(toast.error).not.toHaveBeenCalled();
  });
});

describe('accounts already signed in on this browser', () => {
  beforeEach(() => {
    authState.isAuthenticated = false;
    authState.user = null;
    accountsState = [
      {
        id: 'ada',
        email: 'ada@example.test',
        user_name: 'Ada',
        role: 'pro',
        active: false,
        signed_in: true,
      },
      {
        id: 'bob',
        email: 'bob@example.test',
        user_name: 'Bob',
        role: 'free',
        active: false,
        signed_in: false,
      },
    ];
    switchAccountMock.mockReset().mockResolvedValue(undefined);
    removeAccountMock.mockReset().mockResolvedValue(undefined);
  });

  it('are offered before the sign-in form', () => {
    render(<LoginPage />);

    expect(screen.getByRole('heading', { name: 'Choose an account' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Ada/ })).toBeInTheDocument();
    expect(screen.getByText(/bob@example\.test · Signed out/)).toBeInTheDocument();
    expect(screen.queryByLabelText('Password')).not.toBeInTheDocument();
  });

  it('continue as a signed-in account without a password', async () => {
    query = new URLSearchParams({ next: '/dashboard/settings' });
    render(<LoginPage />);

    fireEvent.click(screen.getByRole('button', { name: /Ada/ }));

    await waitFor(() => expect(switchAccountMock).toHaveBeenCalledWith('ada'));
    await waitFor(() => expect(pushMock).toHaveBeenCalledWith('/dashboard/settings'));
    expect(loginMock).not.toHaveBeenCalled();
  });

  it('send a signed-out account to the form with its address filled in', () => {
    render(<LoginPage />);

    fireEvent.click(screen.getByRole('button', { name: /^B/ }));

    expect(screen.getByLabelText('Email or login name')).toHaveValue('bob@example.test');
    expect(switchAccountMock).not.toHaveBeenCalled();
  });

  it('can each be removed from the browser', async () => {
    render(<LoginPage />);

    fireEvent.click(screen.getByRole('button', { name: 'Remove bob@example.test' }));

    await waitFor(() => expect(removeAccountMock).toHaveBeenCalledWith('bob'));
  });

  it('give way to the form for another account, and come back', () => {
    render(<LoginPage />);

    fireEvent.click(screen.getByRole('button', { name: 'Use another account' }));
    expect(screen.getByLabelText('Email or login name')).toHaveValue('');

    fireEvent.click(screen.getByRole('button', { name: 'Back to your accounts' }));
    expect(screen.getByRole('heading', { name: 'Choose an account' })).toBeInTheDocument();
  });

  it('do not stop a signed-in visitor from adding one', () => {
    authState.isAuthenticated = true;
    authState.user = { id: 'ada', email: 'ada@example.test', role: 'pro' };
    query = new URLSearchParams({ add: '1', next: '/dashboard' });
    render(<LoginPage />);

    expect(replaceMock).not.toHaveBeenCalled();
    expect(screen.getByRole('heading', { name: 'Add another account' })).toBeInTheDocument();
    expect(screen.getByLabelText('Email or login name')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(pushMock).toHaveBeenCalledWith('/dashboard');
  });
});

function renderLogin({ ssoOffered = true, phoneAuth = false } = {}) {
  return render(
    <SiteConfigProvider
      initialConfig={{
        ...buildTimeSiteConfig,
        features: { ...buildTimeSiteConfig.features, phoneAuth },
        sso: { enabled: ssoOffered },
      }}
    >
      <LoginPage />
    </SiteConfigProvider>,
  );
}

const ssoEntry = () => screen.queryByRole('button', { name: 'Log in with SSO' });

describe('the single sign-on entry', () => {
  beforeEach(() => {
    authState.isAuthenticated = false;
    authState.user = null;
  });

  it('is absent unless the gateway offers single sign-on', () => {
    // The default configuration is also what an older gateway resolves to.
    render(<LoginPage />);
    expect(ssoEntry()).not.toBeInTheDocument();
    cleanup();

    renderLogin({ ssoOffered: false });
    expect(ssoEntry()).not.toBeInTheDocument();
    expect(document.querySelector('[data-auth="sso"]')).toBeNull();
  });

  it('is one entry under the password form, after a divider', () => {
    renderLogin();

    const block = document.querySelector('[data-auth="sso"]')!;
    expect(block).toHaveTextContent('or');
    // One entry whichever provider answers: the page names no organization.
    expect(block.querySelectorAll('button')).toHaveLength(1);
    expect(block).toContainElement(ssoEntry());
    const form = screen.getByLabelText('Password').closest('form')!;
    expect(form.compareDocumentPosition(block) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it('is under the SMS form as well', () => {
    renderLogin({ phoneAuth: true });
    fireEvent.click(screen.getByRole('button', { name: 'SMS code login' }));

    expect(screen.getByLabelText('Mobile number')).toBeInTheDocument();
    expect(ssoEntry()).toBeInTheDocument();
  });

  it('waits behind the account chooser, with the form', () => {
    accountsState = [
      { id: 'ada', email: 'ada@example.test', role: 'pro', active: false, signed_in: true },
    ];
    renderLogin();
    expect(ssoEntry()).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Use another account' }));
    expect(ssoEntry()).toBeInTheDocument();
  });

  it('is offered when adding another account', () => {
    authState.isAuthenticated = true;
    authState.user = { id: 'ada', email: 'ada@example.test', role: 'pro' };
    query = new URLSearchParams({ add: '1' });
    renderLogin();

    expect(ssoEntry()).toBeInTheDocument();
  });
});

describe('a password that is refused for an address of an organization', () => {
  const refused = (details?: Record<string, unknown>) =>
    new APIError('INVALID_CREDENTIALS', 'Invalid email or password', 401, details);
  const organization = { sso_sign_in: { provider_name: 'Example University' } };
  const line = () =>
    screen.queryByText('Accounts of Example University must sign in through single sign-on.');
  const action = () =>
    within(line()!.parentElement!).getByRole('button', { name: 'Log in with SSO' });

  function signIn(identifier: string) {
    fireEvent.change(screen.getByLabelText('Email or login name'), {
      target: { value: identifier },
    });
    fireEvent.change(screen.getByLabelText('Password'), { target: { value: 'Old-Secret-1' } });
    fireEvent.click(screen.getByRole('button', { name: 'Log In' }));
  }

  beforeEach(() => {
    authState.isAuthenticated = false;
    authState.user = null;
    loginMock.mockReset();
    sso.discoverSso.mockReset();
  });

  it('says under the error that such accounts sign in through single sign-on', async () => {
    loginMock.mockRejectedValue(refused(organization));
    renderLogin();
    signIn('alice@example.edu');

    await waitFor(() => expect(line()).toBeInTheDocument());
    // The usual error is still there, and comes first.
    const error = screen.getByRole('alert');
    expect(error).toHaveTextContent(/password/i);
    expect(error.compareDocumentPosition(line()!) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(action()).toBeEnabled();
  });

  it('draws the action as a filled button in the console\u2019s own look, not as one more line of the notice', async () => {
    loginMock.mockRejectedValue(refused(organization));
    renderLogin();
    signIn('alice@example.edu');
    await waitFor(() => expect(line()).toBeInTheDocument());

    expect(action()).toHaveClass('bg-blue-600', 'text-white', 'rounded-md');
    // The link at the foot of the page keeps the look of a link.
    const entries = screen.getAllByRole('button', { name: 'Log in with SSO' });
    expect(entries).toHaveLength(2);
    expect(entries.find((entry) => entry !== action())).not.toHaveClass('bg-blue-600');
  });

  it('starts the single sign-on for the address that was typed, without asking for it again', async () => {
    query = new URLSearchParams({ next: '/dashboard/keys' });
    loginMock.mockRejectedValue(refused(organization));
    sso.discoverSso.mockResolvedValue('https://idp.example.edu/authorize?state=abc');
    renderLogin();
    signIn('alice@example.edu');
    await waitFor(() => expect(line()).toBeInTheDocument());

    fireEvent.click(action());

    await waitFor(() =>
      expect(navigateToMock).toHaveBeenCalledWith('https://idp.example.edu/authorize?state=abc'),
    );
    expect(sso.discoverSso).toHaveBeenCalledExactlyOnceWith('alice@example.edu', '/dashboard/keys');
    // The step that asks for an address was never shown.
    expect(screen.queryByLabelText('Work or school email')).not.toBeInTheDocument();
  });

  it('says why on the single sign-on step, with the address filled in, when it cannot start', async () => {
    loginMock.mockRejectedValue(refused(organization));
    sso.discoverSso.mockResolvedValue(null);
    renderLogin();
    signIn('alice@example.edu');
    await waitFor(() => expect(line()).toBeInTheDocument());

    fireEvent.click(action());

    expect(await screen.findByLabelText('Work or school email')).toHaveValue('alice@example.edu');
    expect(
      screen.getByText(
        'Your organization has not set up single sign-on here. Use another sign-in method.',
      ),
    ).toBeInTheDocument();
    expect(navigateToMock).not.toHaveBeenCalled();
  });

  it('shows nothing more for a wrong password of any other address', async () => {
    loginMock.mockRejectedValue(refused());
    renderLogin();
    signIn('someone@mail.example.org');

    expect(await screen.findByRole('alert')).toBeInTheDocument();
    expect(screen.queryByText(/must sign in through single sign-on/)).not.toBeInTheDocument();
    // Only the entry that the page always has.
    expect(screen.getAllByRole('button', { name: 'Log in with SSO' })).toHaveLength(1);
  });

  it('takes the line away when the address in the field is changed', async () => {
    loginMock.mockRejectedValue(refused(organization));
    renderLogin();
    signIn('alcie@example.edu');
    await waitFor(() => expect(line()).toBeInTheDocument());

    fireEvent.change(screen.getByLabelText('Email or login name'), {
      target: { value: 'alice@example.edu' },
    });

    // The line was about the address that was refused, and its action would
    // start the sign-on for that one.
    await waitFor(() => expect(line()).not.toBeInTheDocument());
    expect(screen.getAllByRole('button', { name: 'Log in with SSO' })).toHaveLength(1);
    expect(sso.discoverSso).not.toHaveBeenCalled();
  });

  it('takes the line away with the next try', async () => {
    loginMock.mockRejectedValueOnce(refused(organization)).mockRejectedValueOnce(refused());
    renderLogin();
    signIn('alice@example.edu');
    await waitFor(() => expect(line()).toBeInTheDocument());

    signIn('someone@mail.example.org');

    await waitFor(() => expect(line()).not.toBeInTheDocument());
  });
});

describe('the single sign-on email step', () => {
  beforeEach(() => {
    authState.isAuthenticated = false;
    authState.user = null;
    sso.discoverSso.mockReset();
  });

  function openStep() {
    fireEvent.click(ssoEntry()!);
    return screen.getByLabelText('Work or school email');
  }

  function submitEmail(email: string) {
    fireEvent.change(openStep(), { target: { value: email } });
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }));
  }

  it('takes the place of the form, and gives it back', () => {
    renderLogin({ phoneAuth: true });
    openStep();

    // The step says what it is for, in place of the sign-in form's own line.
    expect(
      screen.getByText(
        'Enter your work or school email. We will send you to your organization to sign in.',
      ),
    ).toBeInTheDocument();

    expect(screen.queryByLabelText('Password')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'SMS code login' })).not.toBeInTheDocument();
    expect(ssoEntry()).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Continue' })).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Back to log in' }));
    expect(screen.getByLabelText('Password')).toBeInTheDocument();
    expect(screen.queryByLabelText('Work or school email')).not.toBeInTheDocument();
  });

  it('starts with an address already typed into the form', () => {
    renderLogin();
    fireEvent.change(screen.getByLabelText('Email or login name'), {
      target: { value: 'alice@example.edu' },
    });

    expect(openStep()).toHaveValue('alice@example.edu');
  });

  it('sends the browser to the provider that answers for the email', async () => {
    query = new URLSearchParams({ next: '/authorize?client_id=cloud-agent' });
    sso.discoverSso.mockResolvedValue('https://idp.example.edu/authorize?state=abc');
    renderLogin();

    submitEmail('  alice@example.edu ');

    await waitFor(() =>
      expect(navigateToMock).toHaveBeenCalledWith('https://idp.example.edu/authorize?state=abc'),
    );
    // The page it comes back to goes on to where the visitor was going.
    expect(sso.discoverSso).toHaveBeenCalledExactlyOnceWith(
      'alice@example.edu',
      '/authorize?client_id=cloud-agent',
    );
    // Leaving: the button stays busy rather than inviting a second attempt.
    expect(screen.getByRole('button', { name: 'Continue' })).toBeDisabled();

    // Back from the provider, the browser can show this same document again
    // from its back-forward cache: the form must be usable, not left busy.
    act(() => {
      window.dispatchEvent(Object.assign(new Event('pageshow'), { persisted: true }));
    });
    expect(screen.getByRole('button', { name: 'Continue' })).toBeEnabled();
  });

  it('says so, and stays, when no provider answers for the email', async () => {
    sso.discoverSso.mockResolvedValue(null);
    renderLogin();

    submitEmail('alice@nowhere.test');

    expect(
      await screen.findByText(
        'Your organization has not set up single sign-on here. Use another sign-in method.',
      ),
    ).toBeInTheDocument();
    expect(screen.getByLabelText('Work or school email')).toHaveValue('alice@nowhere.test');
    expect(screen.getByRole('button', { name: 'Continue' })).toBeEnabled();
    expect(navigateToMock).not.toHaveBeenCalled();
  });

  it.each([
    [503, 'Single sign-on is unavailable right now. Use another sign-in method.'],
    [429, 'Too many sign-in attempts. Please try again later.'],
  ])('explains a %i from the gateway', async (status, message) => {
    sso.discoverSso.mockRejectedValue(new APIError('UNKNOWN_ERROR', 'raw gateway text', status));
    renderLogin();

    submitEmail('alice@example.edu');

    expect(await screen.findByRole('alert')).toHaveTextContent(message);
    expect(screen.getByLabelText('Work or school email')).toBeInTheDocument();
    expect(navigateToMock).not.toHaveBeenCalled();
  });

  it('asks for a real address before asking the gateway', async () => {
    renderLogin();

    submitEmail('not-an-email');

    expect(await screen.findByText('Please enter a valid email address')).toBeInTheDocument();
    expect(sso.discoverSso).not.toHaveBeenCalled();
  });
});

describe('single sign-on under a distribution\u2019s sign-in skin', () => {
  // The class names a distribution's module hands the shared forms.
  const SKIN: AuthAppearance = {
    form: 'x-form',
    field: 'x-field',
    label: 'x-label',
    labelRow: 'x-label-row',
    input: 'x-input',
    inputError: 'x-input-error',
    hint: 'x-hint',
    error: 'x-error',
    linkButton: 'x-link',
    submit: 'x-submit',
    notice: 'x-notice',
    noticeError: 'x-notice-error',
    noticeOk: 'x-notice-ok',
    consentBlock: 'x-consent',
    loading: 'x-loading',
    loadingWrap: 'x-loading-wrap',
  };

  function renderSkinned() {
    return render(
      <AuthAppearanceProvider value={SKIN}>
        <SiteConfigProvider initialConfig={{ ...buildTimeSiteConfig, sso: { enabled: true } }}>
          <LoginPage />
        </SiteConfigProvider>
      </AuthAppearanceProvider>,
    );
  }

  beforeEach(() => {
    authState.isAuthenticated = false;
    authState.user = null;
  });

  it('draws the entry in the skin\u2019s own link and small print', () => {
    renderSkinned();

    const block = document.querySelector<HTMLElement>('[data-auth="sso"]')!;
    expect(ssoEntry()).toHaveClass('x-link');
    expect(within(block).getByText('or')).toHaveClass('x-hint');
    // The rules beside the neutral divider are the console's colors, not the skin's.
    expect(block.querySelector('[aria-hidden="true"]')).toBeNull();
  });

  it('keeps the way back out of the form, in the row the page spaces itself', () => {
    renderSkinned();
    fireEvent.click(ssoEntry()!);

    const back = screen.getByRole('button', { name: 'Back to log in' });
    expect(back).toHaveClass('x-link');
    // A distribution's form class need not space its children.
    expect(back.closest('form')).toBeNull();
    expect(back.closest('[data-auth="secondary-actions"]')).toHaveClass('mt-4');
    expect(screen.getByRole('button', { name: 'Continue' })).toHaveClass('x-submit');
    expect(screen.getByLabelText('Work or school email')).toHaveClass('x-input');
  });

  it('draws the action of the notice in the skin\u2019s own link, not in its form button', async () => {
    // A module styles this action itself, through its link class and the
    // `[data-auth="notice"] button` hook of its style sheet.
    loginMock.mockReset().mockRejectedValue(
      new APIError('INVALID_CREDENTIALS', 'Invalid email or password', 401, {
        sso_sign_in: { provider_name: 'Example University' },
      }),
    );
    renderSkinned();
    fireEvent.change(screen.getByLabelText('Email or login name'), {
      target: { value: 'alice@example.edu' },
    });
    fireEvent.change(screen.getByLabelText('Password'), { target: { value: 'Old-Secret-1' } });
    fireEvent.click(screen.getByRole('button', { name: 'Log In' }));

    const line = await screen.findByText(
      'Accounts of Example University must sign in through single sign-on.',
    );
    const action = within(line.parentElement!).getByRole('button', { name: 'Log in with SSO' });
    expect(action).toHaveClass('x-link');
    expect(action).not.toHaveClass('x-submit');
    expect(action.closest('[data-auth="notice"]')).not.toBeNull();
    // No mark of the console's own button either.
    expect(action).toHaveTextContent(/^Log in with SSO$/);
  });

  it('does the same for declining a waiting identity', async () => {
    authState.isAuthenticated = true;
    authState.user = { id: 'alice', email: 'alice@example.edu', role: 'free' };
    query = new URLSearchParams({ sso: 'link' });
    sso.getPendingSsoLink.mockReset().mockResolvedValue({
      provider_id: 'example-univ',
      provider_name: 'Example University',
      email: 'alice@example.edu',
    });
    renderSkinned();

    const decline = await screen.findByRole('button', { name: 'Not now' });
    expect(decline).toHaveClass('x-link');
    expect(decline.closest('[data-auth="form"]')).toBeNull();
    expect(decline.closest('[data-auth="secondary-actions"]')).toHaveClass('mt-4');
  });
});

describe('a failed single sign-on (?sso_error)', () => {
  beforeEach(() => {
    authState.isAuthenticated = false;
    authState.user = null;
  });

  it.each([
    ['unavailable', 'Single sign-on is unavailable right now. Use another sign-in method.'],
    ['rate_limited', 'Too many sign-in attempts. Please try again later.'],
    ['cancelled', 'Single sign-on was cancelled.'],
    ['expired', 'The sign-in took too long. Start again.'],
    ['failed', 'Single sign-on failed. Try again later.'],
    [
      'email_untrusted',
      'We could not confirm the email of this organization account. Contact your administrator.',
    ],
    [
      'identity_conflict',
      'This account is already connected to a different identity from the same organization. Contact your administrator.',
    ],
    ['identity_in_use', 'This organization account is already connected to another account.'],
    [
      'email_in_use',
      'The email of this organization account already belongs to another account here. Sign in to that account to connect it.',
    ],
    [
      'no_account',
      'This organization account has no account here yet. Contact your administrator.',
    ],
    ['pending', 'Your registration is pending admin approval.'],
    ['suspended', 'This account is suspended.'],
    ['inactive', 'This account is not active. Please contact support.'],
    [
      'browser_full',
      'This browser is already signed in to the maximum number of accounts. Sign one of them out first.',
    ],
    [
      'organization_connection',
      'This account belongs to an organization. Sign in through the single sign-on of your organization.',
    ],
    // A code from a later gateway reads as a plain failure.
    ['something_new', 'Single sign-on failed. Try again later.'],
  ])('explains %s above the form', (code, message) => {
    query = new URLSearchParams({ sso_error: code });
    renderLogin();

    const notice = screen.getByRole('alert');
    expect(notice).toHaveTextContent(message);
    const form = screen.getByLabelText('Password').closest('form')!;
    expect(notice.compareDocumentPosition(form) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it('is shown to a visitor who is signed in, rather than sending them on', () => {
    // browser_full can only happen to one: the chooser is where it is fixed.
    authState.isAuthenticated = true;
    authState.user = { id: 'ada', email: 'ada@example.test', role: 'pro' };
    accountsState = [
      { id: 'ada', email: 'ada@example.test', role: 'pro', active: true, signed_in: true },
    ];
    query = new URLSearchParams({ sso_error: 'browser_full' });
    renderLogin();

    expect(replaceMock).not.toHaveBeenCalled();
    expect(screen.getByRole('alert')).toHaveTextContent('maximum number of accounts');
    expect(screen.getByRole('button', { name: 'Remove ada@example.test' })).toBeInTheDocument();
  });
});

describe('coming back signed in (?sso=complete)', () => {
  beforeEach(() => {
    authState.isAuthenticated = false;
    authState.user = null;
    completeExternalSignInMock.mockReset().mockResolvedValue(undefined);
  });

  it('takes up the session, then goes on to where the visitor was going', async () => {
    query = new URLSearchParams({ sso: 'complete', next: '/dashboard/settings' });
    let finish: () => void = () => undefined;
    completeExternalSignInMock.mockReturnValue(
      new Promise<void>((resolve) => {
        finish = resolve;
      }),
    );
    renderLogin();

    // The loading state, never the form.
    expect(screen.getByText('Signing you in…')).toBeInTheDocument();
    expect(screen.getByRole('status')).toBeInTheDocument();
    expect(screen.queryByLabelText('Password')).not.toBeInTheDocument();
    expect(ssoEntry()).not.toBeInTheDocument();
    expect(completeExternalSignInMock).toHaveBeenCalled();
    expect(replaceMock).not.toHaveBeenCalled();

    finish();
    await waitFor(() => expect(replaceMock).toHaveBeenCalledWith('/dashboard/settings'));
    expect(loginMock).not.toHaveBeenCalled();
  });

  it('does not send an already signed-in tab on before the new session is taken up', async () => {
    // The tab may still show the account it had before the round trip.
    authState.isAuthenticated = true;
    authState.user = { id: 'before', email: 'before@example.test', role: 'pro' };
    query = new URLSearchParams({ sso: 'complete', next: '/dashboard/keys' });
    completeExternalSignInMock.mockReturnValue(new Promise<void>(() => undefined));
    renderLogin();

    expect(screen.getByText('Signing you in…')).toBeInTheDocument();
    expect(replaceMock).not.toHaveBeenCalled();
  });

  it.each(['https://evil.test/phish', '//evil.test/phish'])(
    'never follows an off-site next (%j)',
    async (next) => {
      query = new URLSearchParams({ sso: 'complete', next });
      renderLogin();

      await waitFor(() => expect(replaceMock).toHaveBeenCalledWith('/dashboard'));
    },
  );

  it('falls back to the form, with the reason, when the session cannot be taken up', async () => {
    query = new URLSearchParams({ sso: 'complete', next: '/dashboard/settings' });
    completeExternalSignInMock.mockRejectedValue(new Error('no session'));
    renderLogin();

    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Single sign-on failed. Try again later.',
    );
    expect(screen.getByLabelText('Password')).toBeInTheDocument();
    expect(screen.queryByText('Signing you in…')).not.toBeInTheDocument();
    expect(replaceMock).not.toHaveBeenCalled();
  });
});

describe('an identity waiting for the account owner (?sso=link)', () => {
  const waiting = {
    provider_id: 'example-univ',
    provider_name: 'Example University',
    email: 'alice@example.edu',
  };
  const panel = () =>
    screen.queryByRole('heading', { name: 'Connect your Example University account?' });
  const linkNotice = () =>
    screen.queryByText(
      'An account already exists for this email. Sign in the way you usually do to connect your Example University account.',
    );

  beforeEach(() => {
    authState.isAuthenticated = false;
    authState.user = null;
    query = new URLSearchParams({ sso: 'link', next: '/dashboard/keys' });
    sso.getPendingSsoLink.mockReset().mockResolvedValue(waiting);
    sso.confirmSsoLink.mockReset().mockResolvedValue({ message: 'Single sign-on connected.' });
    sso.cancelSsoLink
      .mockReset()
      .mockResolvedValue({ message: 'Single sign-on was not connected.' });
    loginMock.mockReset().mockResolvedValue(undefined);
  });

  it('never sends a signed-in visitor on before the question is answered', async () => {
    authState.isAuthenticated = true;
    authState.user = { id: 'alice', email: 'alice@example.edu', role: 'free' };
    renderLogin();

    // Read from the cookie first; nothing is drawn, and nobody is sent on.
    expect(screen.getByRole('status')).toBeInTheDocument();
    expect(await screen.findByRole('heading', { name: /Connect your/ })).toBeInTheDocument();
    expect(replaceMock).not.toHaveBeenCalled();
  });

  it('does not send the owner to the provider again after a mistyped password', async () => {
    // The gateway names the sign-on for every address of the domain. Here the
    // round trip to the provider is made already, and the account has its password.
    loginMock.mockRejectedValue(
      new APIError('INVALID_CREDENTIALS', 'Invalid email or password', 401, {
        sso_sign_in: { provider_name: 'Example University' },
      }),
    );
    renderLogin();
    expect(await screen.findByText(/Sign in the way you usually do/)).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText('Password'), { target: { value: 'Mistyped-1' } });
    fireEvent.click(screen.getByRole('button', { name: 'Log In' }));

    expect(await screen.findByRole('alert')).toHaveTextContent(/password/i);
    expect(screen.queryByText(/must sign in through single sign-on/)).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Log in with SSO' })).not.toBeInTheDocument();
    expect(linkNotice()).toBeInTheDocument();
  });

  it('says the sign-in took too long when nothing is waiting any more', async () => {
    sso.getPendingSsoLink.mockResolvedValue(null);
    renderLogin();

    expect(await screen.findByRole('alert')).toHaveTextContent(
      'The sign-in took too long. Start again.',
    );
    expect(screen.getByLabelText('Email or login name')).toHaveValue('');
    expect(screen.getByLabelText('Password')).toBeInTheDocument();
    expect(panel()).not.toBeInTheDocument();
    expect(linkNotice()).not.toBeInTheDocument();
  });

  it('says before the button that the account then signs in through single sign-on only', async () => {
    authState.isAuthenticated = true;
    authState.user = { id: 'alice', email: 'alice@example.edu', role: 'free' };
    sso.getPendingSsoLink.mockResolvedValue({ ...waiting, sso_only_after_link: true });
    renderLogin();

    const notice = await screen.findByText(
      'After you connect it, this account signs in through single sign-on only. Its password is removed.',
    );
    const connect = screen.getByRole('button', { name: 'Connect' });
    expect(notice.compareDocumentPosition(connect) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    // The sentences the step always has stay.
    expect(
      screen.getByText(
        'If you did not create this account yourself, review its API keys after connecting.',
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        'alice@example.edu will be able to sign in to this account through Example University.',
      ),
    ).toBeInTheDocument();
  });

  it('says nothing of the password to a platform administrator, which keeps it', async () => {
    authState.isAuthenticated = true;
    authState.user = { id: 'alice', email: 'alice@example.edu', role: 'admin', is_admin: true };
    sso.getPendingSsoLink.mockResolvedValue({ ...waiting, sso_only_after_link: true });
    renderLogin();

    expect(await screen.findByRole('button', { name: 'Connect' })).toBeInTheDocument();
    expect(screen.queryByText(/Its password is removed/)).not.toBeInTheDocument();
  });

  it('says nothing of the password to an account that keeps it', async () => {
    authState.isAuthenticated = true;
    authState.user = { id: 'alice', email: 'alice@example.edu', role: 'free' };
    sso.getPendingSsoLink.mockResolvedValue({ ...waiting, sso_only_after_link: false });
    renderLogin();

    expect(await screen.findByRole('button', { name: 'Connect' })).toBeInTheDocument();
    expect(screen.queryByText(/Its password is removed/)).not.toBeInTheDocument();
  });

  it('asks the owner directly when the browser is already using that account', async () => {
    // Compared the way the gateway compares it: without regard to case.
    authState.isAuthenticated = true;
    authState.user = { id: 'alice', email: 'Alice@Example.EDU', role: 'free' };
    renderLogin();

    expect(await screen.findByRole('heading', { name: /Connect your/ })).toBe(panel());
    expect(
      screen.getByText(
        'alice@example.edu will be able to sign in to this account through Example University.',
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        'If you did not create this account yourself, review its API keys after connecting.',
      ),
    ).toBeInTheDocument();
    expect(screen.queryByLabelText('Password')).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Connect' }));
    // Replaced: going back must not return to a question that is answered.
    await waitFor(() => expect(replaceMock).toHaveBeenCalledWith('/dashboard/keys'));
    expect(pushMock).not.toHaveBeenCalled();
    expect(sso.confirmSsoLink).toHaveBeenCalledTimes(1);
    expect(sso.cancelSsoLink).not.toHaveBeenCalled();
  });

  it('reads the profile again after the link, before it goes on: the account may have no password now', async () => {
    authState.isAuthenticated = true;
    authState.user = { id: 'alice', email: 'alice@example.edu', role: 'free' };
    const order: string[] = [];
    sso.confirmSsoLink.mockImplementation(async () => {
      order.push('link');
      return { message: 'Single sign-on connected.' };
    });
    refreshUserMock.mockImplementation(async () => {
      order.push('profile');
      return true;
    });
    replaceMock.mockImplementation(() => {
      order.push('next page');
    });
    renderLogin();

    fireEvent.click(await screen.findByRole('button', { name: 'Connect' }));

    await waitFor(() => expect(order).toEqual(['link', 'profile', 'next page']));
    // One read was enough.
    expect(refreshUserMock).toHaveBeenCalledTimes(1);
  });

  it('reads the profile once more when the first read after the link fails, and only then goes on', async () => {
    // The link is made, and the gateway is busy for the read that follows it. The
    // next pages would go on with the profile of before the link.
    authState.isAuthenticated = true;
    authState.user = { id: 'alice', email: 'alice@example.edu', role: 'free' };
    refreshUserMock.mockResolvedValueOnce(false).mockResolvedValueOnce(true);
    renderLogin();

    fireEvent.click(await screen.findByRole('button', { name: 'Connect' }));

    await waitFor(() => expect(refreshUserMock).toHaveBeenCalledTimes(1));
    // Not before the second read.
    expect(replaceMock).not.toHaveBeenCalled();
    await waitFor(() => expect(replaceMock).toHaveBeenCalledWith('/dashboard/keys'), {
      timeout: 3000,
    });
    expect(refreshUserMock).toHaveBeenCalledTimes(2);
    expect(sso.confirmSsoLink).toHaveBeenCalledTimes(1);
  });

  it('goes on all the same when the second read fails too: the link is made', async () => {
    authState.isAuthenticated = true;
    authState.user = { id: 'alice', email: 'alice@example.edu', role: 'free' };
    refreshUserMock.mockResolvedValue(false);
    renderLogin();

    fireEvent.click(await screen.findByRole('button', { name: 'Connect' }));

    await waitFor(() => expect(replaceMock).toHaveBeenCalledWith('/dashboard/keys'), {
      timeout: 3000,
    });
    expect(refreshUserMock).toHaveBeenCalledTimes(2);
  });

  it('drops the identity on "Not now", and goes on', async () => {
    authState.isAuthenticated = true;
    authState.user = { id: 'alice', email: 'alice@example.edu', role: 'free' };
    renderLogin();

    fireEvent.click(await screen.findByRole('button', { name: 'Not now' }));

    await waitFor(() => expect(replaceMock).toHaveBeenCalledWith('/dashboard/keys'));
    expect(pushMock).not.toHaveBeenCalled();
    expect(sso.cancelSsoLink).toHaveBeenCalledTimes(1);
    expect(sso.confirmSsoLink).not.toHaveBeenCalled();
  });

  it('asks a signed-out visitor to sign in the usual way first, then asks', async () => {
    renderLogin();

    expect(await screen.findByLabelText('Email or login name')).toHaveValue('alice@example.edu');
    expect(linkNotice()).toBeInTheDocument();
    expect(panel()).not.toBeInTheDocument();
    // A second round trip would replace the identity that is waiting.
    expect(ssoEntry()).not.toBeInTheDocument();

    loginMock.mockImplementation(async () => {
      authState = {
        ...authState,
        isAuthenticated: true,
        user: { id: 'alice', email: 'alice@example.edu', role: 'free' },
      };
    });
    fireEvent.change(screen.getByLabelText('Password'), { target: { value: 'Secret-1' } });
    fireEvent.click(screen.getByRole('button', { name: 'Log In' }));

    // The sign-in itself is the usual one, and it does not leave the page.
    expect(await screen.findByRole('heading', { name: /Connect your/ })).toBe(panel());
    expect(loginMock).toHaveBeenCalledWith('alice@example.edu', 'Secret-1');
    expect(pushMock).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: 'Connect' }));
    await waitFor(() => expect(replaceMock).toHaveBeenCalledWith('/dashboard/keys'));
  });

  it('asks the same of a visitor signed in to a different account', async () => {
    authState.isAuthenticated = true;
    authState.user = { id: 'bob', email: 'bob@example.test', role: 'free' };
    accountsState = [
      { id: 'bob', email: 'bob@example.test', role: 'free', active: true, signed_in: true },
    ];
    renderLogin();

    // The form, not the chooser: it is what the notice asks for.
    expect(await screen.findByLabelText('Email or login name')).toHaveValue('alice@example.edu');
    expect(linkNotice()).toBeInTheDocument();
    expect(panel()).not.toBeInTheDocument();
    expect(replaceMock).not.toHaveBeenCalled();
  });

  it('asks after an SMS sign-in too', async () => {
    phoneLoginMock.mockReset().mockImplementation(async () => {
      authState = {
        ...authState,
        isAuthenticated: true,
        user: { id: 'alice', email: 'alice@example.edu', role: 'free' },
      };
    });
    renderLogin({ phoneAuth: true });
    fireEvent.click(await screen.findByRole('button', { name: 'SMS code login' }));
    fireEvent.change(screen.getByLabelText('Mobile number'), { target: { value: '13812345678' } });
    fireEvent.change(screen.getByLabelText('Verification code'), { target: { value: '123456' } });
    fireEvent.click(screen.getByRole('button', { name: 'Log In' }));

    expect(await screen.findByRole('heading', { name: /Connect your/ })).toBe(panel());
    expect(pushMock).not.toHaveBeenCalled();
  });

  it.each([
    [
      409,
      'This single sign-on belongs to a different email address than the account you are signed in to.',
    ],
    [403, 'Account is not active.'],
  ])('shows why the gateway refused with %i', async (status, message) => {
    authState.isAuthenticated = true;
    authState.user = { id: 'alice', email: 'alice@example.edu', role: 'free' };
    // A 409 otherwise reads as "This email is already registered".
    sso.confirmSsoLink.mockRejectedValue(new APIError('USER_ALREADY_EXISTS', message, status));
    renderLogin();

    fireEvent.click(await screen.findByRole('button', { name: 'Connect' }));

    expect(await screen.findByRole('alert')).toHaveTextContent(message);
    expect(pushMock).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: 'Connect' })).toBeEnabled();
  });

  it('says the sign-in took too long when the identity expired before the answer', async () => {
    authState.isAuthenticated = true;
    authState.user = { id: 'alice', email: 'alice@example.edu', role: 'free' };
    sso.confirmSsoLink.mockRejectedValue(new APIError('UNKNOWN_ERROR', 'Nothing is waiting.', 404));
    renderLogin();

    fireEvent.click(await screen.findByRole('button', { name: 'Connect' }));

    expect(await screen.findByRole('alert')).toHaveTextContent(
      'The sign-in took too long. Start again.',
    );
    // Nothing left to connect or to drop; the visitor is signed in and goes on.
    expect(screen.queryByRole('button', { name: 'Connect' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Not now' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }));
    expect(pushMock).toHaveBeenCalledWith('/dashboard/keys');
  });
});

describe('a signed-out account that signs in through an identity provider', () => {
  beforeEach(() => {
    authState.isAuthenticated = false;
    authState.user = null;
    accountsState = [
      {
        id: 'carol',
        email: 'carol@example.edu',
        user_name: 'Carol',
        role: 'free',
        active: false,
        signed_in: false,
        sso_provider: { id: 'example-univ', name: 'Example University' },
      },
      {
        id: 'bob',
        email: 'bob@example.test',
        user_name: 'Bob',
        role: 'free',
        active: false,
        signed_in: false,
        sso_provider: null,
      },
    ];
  });

  it('signs in again at its provider, not through the password form', () => {
    query = new URLSearchParams({ next: '/dashboard/settings' });
    renderLogin();

    fireEvent.click(screen.getByRole('button', { name: /^C/ }));

    expect(navigateToMock).toHaveBeenCalledExactlyOnceWith(
      expect.stringMatching(/\/auth\/sso\/example-univ\/start\?return_to=%2Fdashboard%2Fsettings$/),
    );
    expect(screen.queryByLabelText('Password')).not.toBeInTheDocument();
  });

  it('leaves an account with a password on the form', () => {
    renderLogin();

    fireEvent.click(screen.getByRole('button', { name: /^B/ }));

    expect(screen.getByLabelText('Email or login name')).toHaveValue('bob@example.test');
    expect(navigateToMock).not.toHaveBeenCalled();
  });
});
