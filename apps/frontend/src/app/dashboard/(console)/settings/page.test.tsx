// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import toast from 'react-hot-toast';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { AuthUser } from '@/components/providers/AuthProvider';
import type { SsoIdentity } from '@/lib/api/sso';
import { APIError } from '@/lib/utils/errors';

let user: AuthUser;
const refreshUser = vi.hoisted(() => vi.fn());
vi.mock('@/components/providers', () => ({
  useAuth: () => ({ state: { loading: false, isAuthenticated: true, user }, refreshUser }),
}));
const api = vi.hoisted(() => ({
  bindEmail: vi.fn(),
  resendVerification: vi.fn(),
  sendPhoneCode: vi.fn(),
  unbindPhone: vi.fn(),
  updatePassword: vi.fn(),
  updateProfile: vi.fn(),
}));
// The requests single sign-on makes; what reads a code or a refusal stays real.
const sso = vi.hoisted(() => ({
  // Not a request of the page: where a test sets the identities of the
  // account. `readSsoIdentities`, which the section calls, passes them on
  // with what linking one would do.
  listSsoIdentities: vi.fn(),
  readSsoIdentities: vi.fn(),
  onlyProvider: null as { id: string; name: string } | null,
  startSsoReauth: vi.fn(),
  linkSsoIdentity: vi.fn(),
  unlinkSsoIdentity: vi.fn(),
}));
vi.mock('@/lib/api/sso', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api/sso')>()),
  ...sso,
}));
// jsdom's location cannot be watched; the page leaves through this.
const navigateTo = vi.hoisted(() => vi.fn());
vi.mock('@/lib/utils/navigation', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/utils/navigation')>()),
  navigateTo,
}));
vi.mock('react-hot-toast', () => ({ default: { success: vi.fn(), error: vi.fn() } }));
vi.mock('@/lib/api/auth', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api/auth')>()),
  bindEmail: api.bindEmail,
  resendVerification: api.resendVerification,
  sendPhoneCode: api.sendPhoneCode,
  unbindPhone: api.unbindPhone,
}));
vi.mock('@/lib/api/user', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api/user')>()),
  updatePassword: api.updatePassword,
  updateProfile: api.updateProfile,
}));
vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), refresh: vi.fn() }),
}));
vi.mock('@/components/features/auth/ProtectedRoute', () => ({
  ProtectedRoute: ({ children }: { children: React.ReactNode }) => children,
}));

import { LocaleProvider } from '@/components/providers/LocaleProvider';
import { SiteConfigProvider } from '@/components/providers/SiteConfigProvider';
import { buildTimeSiteConfig } from '@/config/site-config';
import zhCN from '@/lib/i18n/messages/zh-CN.json';
import type { Catalog } from '@/lib/i18n/translate';
import SettingsPage from './page';

beforeEach(() => {
  api.bindEmail.mockReset().mockResolvedValue({
    message: 'sent',
    email: 'new@e2e-mail.org',
    email_verified: false,
  });
  api.resendVerification.mockReset().mockResolvedValue({ message: 'sent' });
  api.sendPhoneCode.mockReset().mockResolvedValue({ message: 'sent', retry_after: 60 });
  api.unbindPhone.mockReset().mockResolvedValue({ message: 'Phone number removed.' });
  api.updatePassword.mockReset().mockResolvedValue({ message: 'Password changed successfully.' });
  sso.listSsoIdentities.mockReset().mockResolvedValue([]);
  sso.onlyProvider = null;
  sso.readSsoIdentities.mockReset().mockImplementation(async () => ({
    identities: await sso.listSsoIdentities(),
    sso_only_provider: sso.onlyProvider,
  }));
  sso.startSsoReauth
    .mockReset()
    .mockResolvedValue('https://idp.example.edu/authorize?prompt=login');
  sso.linkSsoIdentity.mockReset().mockResolvedValue('https://idp.example.edu/authorize?state=link');
  sso.unlinkSsoIdentity.mockReset().mockResolvedValue({ message: 'Single sign-on disconnected.' });
  refreshUser.mockReset().mockResolvedValue(undefined);
  navigateTo.mockReset();
  vi.mocked(toast.success).mockReset();
  vi.mocked(toast.error).mockReset();
  window.sessionStorage.clear();
  arriveAt('/dashboard/settings');
  user = {
    id: 'email-user',
    email: 'user@example.test',
    role: 'free',
    is_admin: false,
    has_password: true,
  };
});
afterEach(cleanup);

/** The address the page is loaded at: how a round trip to a provider comes back. */
function arriveAt(url: string) {
  window.history.replaceState(null, '', url);
}

function renderSettings(phoneAuth: boolean, ssoOffered = false) {
  return render(
    <SiteConfigProvider
      initialConfig={{
        ...buildTimeSiteConfig,
        features: { ...buildTimeSiteConfig.features, phoneAuth },
        sso: { enabled: ssoOffered },
      }}
    >
      <SettingsPage />
    </SiteConfigProvider>,
  );
}

describe('the portrait', () => {
  it('shows the saved one again when its removal fails', async () => {
    user = { ...user, avatar_url: 'data:image/png;base64,AAAA' };
    api.updateProfile.mockRejectedValue(new Error('unavailable'));
    renderSettings(false);
    fireEvent.click(screen.getByRole('button', { name: 'Remove' }));
    await waitFor(() => expect(toast.error).toHaveBeenCalled());
    expect(await screen.findByRole('button', { name: 'Remove' })).toBeInTheDocument();
  });

  it('keeps a removal that was saved when only reading the account again fails', async () => {
    user = { ...user, avatar_url: 'data:image/png;base64,AAAA' };
    api.updateProfile.mockResolvedValue(user);
    refreshUser.mockRejectedValue(new Error('unavailable'));
    renderSettings(false);
    fireEvent.click(screen.getByRole('button', { name: 'Remove' }));
    await waitFor(() => expect(toast.error).toHaveBeenCalled());
    expect(screen.queryByRole('button', { name: 'Remove' })).not.toBeInTheDocument();
  });
});

describe('account phone binding', () => {
  it('shows verified phone identity, offers email binding and password setup, and retains profile settings for a phone-only account', () => {
    user = {
      ...user,
      email: null,
      phone: '+8613812345678',
      phone_verified: true,
      has_password: false,
    };
    renderSettings(true);
    expect(screen.getByText('Verified mobile number: +8613812345678')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Send verification email' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Set Password' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Change Nickname' })).toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: 'Change Password' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Bind mobile number' })).not.toBeInTheDocument();
  });

  it('asks a binding account for its current password', () => {
    renderSettings(true);
    const phone = screen.getByRole('heading', { name: 'Mobile Number' }).closest('section')!;
    expect(within(phone).getByLabelText(/^Current password/)).toHaveAttribute('type', 'password');
  });

  it('removes a verified number once the owner gives its password, and says others were signed out', async () => {
    user = { ...user, phone: '+8613812345678', phone_verified: true };
    renderSettings(true);
    const phone = screen.getByRole('heading', { name: 'Mobile Number' }).closest('section')!;
    fireEvent.click(within(phone).getByRole('button', { name: 'Remove number' }));
    expect(
      within(phone).getByText(/every other device signed in to it is signed out/),
    ).toBeInTheDocument();

    fireEvent.click(within(phone).getByRole('button', { name: 'Remove number' }));
    expect(
      await within(phone).findByText('Enter your current password to remove this number.'),
    ).toBeInTheDocument();
    expect(api.unbindPhone).not.toHaveBeenCalled();

    fireEvent.change(within(phone).getByLabelText('Current password'), {
      target: { value: 'current-password' },
    });
    fireEvent.click(within(phone).getByRole('button', { name: 'Remove number' }));
    await waitFor(() =>
      expect(api.unbindPhone).toHaveBeenCalledExactlyOnceWith({ password: 'current-password' }),
    );
    await waitFor(() =>
      expect(toast.success).toHaveBeenCalledWith(
        'Mobile number removed. Every other device was signed out.',
      ),
    );
    expect(refreshUser).toHaveBeenCalled();
  });

  it("says why the number stays when it is the account's only way in", async () => {
    user = { ...user, phone: '+8613812345678', phone_verified: true };
    const onlyWayIn =
      'This phone number is the only way to sign in to this account. Add an email ' +
      'address and a password, or connect single sign-on, before removing it.';
    // What jsonOrThrow makes of a 409: the code is the sign-up one.
    api.unbindPhone.mockRejectedValueOnce(new APIError('USER_ALREADY_EXISTS', onlyWayIn, 409));
    vi.mocked(toast.success).mockClear();
    renderSettings(true);
    const phone = screen.getByRole('heading', { name: 'Mobile Number' }).closest('section')!;
    fireEvent.click(within(phone).getByRole('button', { name: 'Remove number' }));
    fireEvent.change(within(phone).getByLabelText('Current password'), {
      target: { value: 'current-password' },
    });
    fireEvent.click(within(phone).getByRole('button', { name: 'Remove number' }));
    expect(await within(phone).findByText(onlyWayIn)).toBeInTheDocument();
    expect(within(phone).queryByText('This email is already registered')).not.toBeInTheDocument();
    expect(toast.success).not.toHaveBeenCalled();
  });

  it('asks a phone-only account to set a password before it removes its number', () => {
    user = {
      ...user,
      email: null,
      phone: '+8613812345678',
      phone_verified: true,
      has_password: false,
    };
    renderSettings(true);
    const phone = screen.getByRole('heading', { name: 'Mobile Number' }).closest('section')!;
    expect(
      within(phone).getByText('To remove this number, set a password for this account first.'),
    ).toBeInTheDocument();
    expect(within(phone).queryByRole('button', { name: 'Remove number' })).not.toBeInTheDocument();
  });
});

describe('a member of an organization, who signs in through single sign-on only', () => {
  it('is offered no password, to change or to set', () => {
    user = { ...user, has_password: false, sso_only: true };
    renderSettings(true, true);

    expect(screen.queryByRole('heading', { name: 'Set Password' })).not.toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: 'Change Password' })).not.toBeInTheDocument();
    // The rest of the page is as for every account.
    expect(screen.getByRole('heading', { name: 'Change Nickname' })).toBeInTheDocument();
  });

  it('is offered none even while an older password is still on the account', () => {
    user = { ...user, has_password: true, sso_only: true };
    renderSettings(false);

    expect(screen.queryByRole('heading', { name: 'Change Password' })).not.toBeInTheDocument();
  });

  it('shows its email with no way to change it, offers no deletion, and asks for no password', async () => {
    // As the gateway now answers for such an account: no password, whatever
    // the account holds, and the provider to confirm with. It has a phone too.
    user = {
      ...user,
      email: 'carol@example.edu',
      has_password: false,
      sso_only: true,
      phone: '+8613812345678',
      phone_verified: true,
      sso_reauth_provider: { id: 'example-univ', name: 'Example University' },
    };
    sso.listSsoIdentities.mockResolvedValue([
      {
        id: 'i-1',
        provider_id: 'example-univ',
        provider_name: 'Example University',
        email: 'carol@example.edu',
        linked_at: '2026-11-01T00:00:00Z',
        last_login_at: null,
      },
    ]);
    renderSettings(true, true);
    // Its identities are read: the section has said what it offers.
    const single = screen.getByRole('heading', { name: 'Single sign-on' }).closest('section')!;
    await within(single).findByText('Example University');

    // The organization decides its email and its deletion; the gateway refuses both.
    const email = screen.getByRole('heading', { name: 'Email Address' }).closest('section')!;
    expect(email).toHaveTextContent('carol@example.edu');
    expect(email).toHaveTextContent('Managed by your organization');
    expect(within(email).queryByRole('textbox')).not.toBeInTheDocument();
    expect(within(email).queryByRole('button')).not.toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: 'Danger Zone' })).not.toBeInTheDocument();
    // It links a connection of its organization only, and holds that one.
    expect(
      screen.queryByRole('button', { name: 'Connect an SSO account' }),
    ).not.toBeInTheDocument();
    expect(screen.queryByLabelText(/^Current password/)).not.toBeInTheDocument();
    expect(screen.queryByLabelText(/verification code/i)).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Send code/i })).not.toBeInTheDocument();
  });

  it('keeps the password section, the email form and the deletion for an account that is not one', () => {
    user = { ...user, has_password: true, sso_only: false };
    renderSettings(false);

    expect(screen.getByRole('heading', { name: 'Change Password' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Danger Zone' })).toBeInTheDocument();
    const email = screen.getByRole('heading', { name: 'Email Address' }).closest('section')!;
    expect(within(email).getByRole('textbox')).toBeInTheDocument();
  });
});

describe('the email address of an account', () => {
  const emailSection = () =>
    screen.getByRole('heading', { name: 'Email Address' }).closest('section')!;

  it('is marked verified only once its owner proved it', () => {
    user = { ...user, email_verified: true };
    renderSettings(false);
    const section = emailSection();

    expect(within(section).getByText('Verified')).toBeInTheDocument();
    expect(
      within(section).getByText(
        'Your verified email address for signing in and receiving account notifications.',
      ),
    ).toBeInTheDocument();
    expect(
      within(section).queryByRole('button', { name: 'Send a verification link' }),
    ).not.toBeInTheDocument();
  });

  it('is marked unverified while nobody proved it, and gets a link on request', async () => {
    // Signed up while the deployment did not ask for verification.
    user = { ...user, email_verified: false };
    renderSettings(false);
    const section = emailSection();

    expect(within(section).getByText('Not verified')).toBeInTheDocument();
    expect(within(section).queryByText('Verified')).not.toBeInTheDocument();
    expect(
      within(section).getByText(
        'The email address you sign in with. Verify it to receive account notifications.',
      ),
    ).toBeInTheDocument();

    fireEvent.click(within(section).getByRole('button', { name: 'Send a verification link' }));

    await waitFor(() => expect(api.resendVerification).toHaveBeenCalledWith('user@example.test'));
    expect(
      await within(section).findByText(
        'We sent a verification link to user@example.test. Follow it to verify the address.',
      ),
    ).toBeInTheDocument();
    expect(api.bindEmail).not.toHaveBeenCalled();
  });
});

describe('an account that signs in with a login name', () => {
  const setupAdmin = () => ({
    ...user,
    id: 'setup-admin',
    email: null,
    login_name: 'admin',
    role: 'admin',
    is_admin: true,
    has_password: true,
  });
  const emailSection = () =>
    screen.getByRole('heading', { name: 'Email Address' }).closest('section')!;

  it('binds a first email after confirming the current password', async () => {
    user = setupAdmin();
    renderSettings(false);
    const section = emailSection();
    fireEvent.change(section.querySelector('input[type=email]')!, {
      target: { value: 'admin@e2e-mail.org' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Send verification email' }));
    expect(
      await screen.findByText('Enter your current password to confirm this change.'),
    ).toBeInTheDocument();
    expect(api.bindEmail).not.toHaveBeenCalled();

    fireEvent.change(within(section).getByLabelText(/^Current password/), {
      target: { value: 'Secret-1' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Send verification email' }));
    await waitFor(() =>
      expect(api.bindEmail).toHaveBeenCalledWith({
        email: 'admin@e2e-mail.org',
        password: 'Secret-1',
      }),
    );
  });

  it('changes an email it has already bound', () => {
    user = { ...setupAdmin(), email: 'admin@e2e-mail.org' };
    renderSettings(false);
    expect(emailSection()).toContainElement(screen.getByDisplayValue('admin@e2e-mail.org'));
    expect(screen.getByRole('button', { name: 'Change Email' })).toBeInTheDocument();
  });

  it('confirms with its password, not a code, when it also has a verified phone', async () => {
    user = { ...setupAdmin(), phone: '+8613812345678', phone_verified: true };
    renderSettings(true);
    const section = emailSection();
    expect(section.querySelector('input[inputmode=numeric]')).toBeNull();
    fireEvent.change(section.querySelector('input[type=email]')!, {
      target: { value: 'admin@e2e-mail.org' },
    });
    fireEvent.change(within(section).getByLabelText(/^Current password/), {
      target: { value: 'Secret-1' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Send verification email' }));
    await waitFor(() =>
      expect(api.bindEmail).toHaveBeenCalledWith({
        email: 'admin@e2e-mail.org',
        password: 'Secret-1',
      }),
    );
    expect(api.sendPhoneCode).not.toHaveBeenCalled();
  });
});

describe('changes that need the owner', () => {
  const phoneOnly = () => ({
    ...user,
    email: null,
    phone: '+8613812345678',
    phone_verified: true,
    has_password: false,
  });

  it('asks a password account for its current password before changing the email', async () => {
    renderSettings(false);
    const section = screen.getByRole('heading', { name: 'Email Address' }).closest('section')!;
    fireEvent.change(screen.getByDisplayValue('user@example.test'), {
      target: { value: 'new@e2e-mail.org' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Change Email' }));
    expect(
      await screen.findByText('Enter your current password to confirm this change.'),
    ).toBeInTheDocument();
    expect(api.bindEmail).not.toHaveBeenCalled();

    fireEvent.change(within(section).getByLabelText(/^Current password/), {
      target: { value: 'Secret-1' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Change Email' }));
    await waitFor(() =>
      expect(api.bindEmail).toHaveBeenCalledWith({
        email: 'new@e2e-mail.org',
        password: 'Secret-1',
      }),
    );
  });

  it('confirms a phone-only account binding an email with a bind_email code', async () => {
    user = phoneOnly();
    renderSettings(true);
    const emailSection = screen.getByRole('heading', { name: 'Email Address' }).closest('section')!;
    const sendButton = [...emailSection.querySelectorAll('button')].find(
      (button) => button.textContent === 'Send verification code',
    )!;
    fireEvent.click(sendButton);
    await waitFor(() =>
      expect(api.sendPhoneCode).toHaveBeenCalledWith({
        phone: '+8613812345678',
        purpose: 'bind_email',
        turnstileToken: undefined,
      }),
    );
    fireEvent.change(emailSection.querySelector('input[type=email]')!, {
      target: { value: 'new@e2e-mail.org' },
    });
    fireEvent.change(emailSection.querySelector('input[inputmode=numeric]')!, {
      target: { value: '123456' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Send verification email' }));
    await waitFor(() =>
      expect(api.bindEmail).toHaveBeenCalledWith({
        email: 'new@e2e-mail.org',
        phone_code: '123456',
      }),
    );
  });

  it('says in the language chosen that a code was sent', async () => {
    user = phoneOnly();
    render(
      <LocaleProvider locale="zh-CN" catalog={zhCN as Catalog} moduleLocale="">
        <SiteConfigProvider
          initialConfig={{
            ...buildTimeSiteConfig,
            features: { ...buildTimeSiteConfig.features, phoneAuth: true },
          }}
        >
          <SettingsPage />
        </SiteConfigProvider>
      </LocaleProvider>,
    );
    fireEvent.click(screen.getAllByRole('button', { name: '发送验证码' })[0]);
    expect(await screen.findByText('验证码已发送至 +8613812345678。')).toBeInTheDocument();
  });

  it('confirms a first password with a set_password code', async () => {
    user = phoneOnly();
    renderSettings(true);
    const section = screen.getByRole('heading', { name: 'Set Password' }).closest('section')!;
    fireEvent.change(screen.getByLabelText(/^New password/), { target: { value: 'Brand-New-1' } });
    fireEvent.change(screen.getByLabelText(/^Confirm new password/), {
      target: { value: 'Brand-New-1' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Set Password' }));
    expect(
      await screen.findByText('Enter the verification code sent to your phone.'),
    ).toBeInTheDocument();
    expect(api.updatePassword).not.toHaveBeenCalled();

    fireEvent.change(section.querySelector('input[inputmode=numeric]')!, {
      target: { value: '654321' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Set Password' }));
    await waitFor(() =>
      expect(api.updatePassword).toHaveBeenCalledWith('', 'Brand-New-1', '654321'),
    );
  });
});

// An account created by single sign-on has no password and no phone. It
// confirms a sensitive action by signing in at its identity provider again.
describe('confirming through the identity provider', () => {
  const PROVIDER = { id: 'example-univ', name: 'Example University' };
  const ssoOnly = (): AuthUser => ({
    id: 'sso-user',
    email: 'carol@example.edu',
    role: 'free',
    is_admin: false,
    has_password: false,
    sso_reauth_provider: PROVIDER,
  });
  const section = (name: string) => screen.getByRole('heading', { name }).closest('section')!;
  const confirmButton = (within_: HTMLElement) =>
    within(within_).getByRole('button', { name: 'Confirm with Example University' });
  const draft = (purpose: string, value: string, userId = 'sso-user') =>
    window.sessionStorage.setItem(
      'sso-reauth-draft',
      JSON.stringify({ purpose, userId, value, savedAt: Date.now() }),
    );

  beforeEach(() => {
    user = ssoOnly();
  });

  it('offers the provider in place of a password or a code', () => {
    renderSettings(true, true);
    const email = section('Email Address');

    expect(confirmButton(email)).toBeInTheDocument();
    expect(within(email).queryByLabelText(/^Current password/)).not.toBeInTheDocument();
    expect(email.querySelector('input[inputmode=numeric]')).toBeNull();
    // A first password can be set: the provider confirms that too.
    expect(confirmButton(section('Set Password'))).toBeInTheDocument();
    expect(screen.queryByText('Identity confirmed. You can continue.')).not.toBeInTheDocument();
  });

  it('leaves for the provider, for this action, to come back to this page', async () => {
    renderSettings(false, true);
    const email = section('Email Address');
    fireEvent.change(email.querySelector('input[type=email]')!, {
      target: { value: 'new@e2e-mail.org' },
    });

    fireEvent.click(confirmButton(email));

    await waitFor(() =>
      expect(navigateTo).toHaveBeenCalledWith('https://idp.example.edu/authorize?prompt=login'),
    );
    expect(sso.startSsoReauth).toHaveBeenCalledExactlyOnceWith('bind_email', '/dashboard/settings');
    // What was typed waits in this tab for the page that comes back.
    expect(JSON.parse(window.sessionStorage.getItem('sso-reauth-draft')!)).toMatchObject({
      purpose: 'bind_email',
      userId: 'sso-user',
      value: 'new@e2e-mail.org',
    });
    expect(api.bindEmail).not.toHaveBeenCalled();
  });

  it('asks for the confirmation before sending anything', async () => {
    renderSettings(false, true);
    const email = section('Email Address');
    fireEvent.change(email.querySelector('input[type=email]')!, {
      target: { value: 'new@e2e-mail.org' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Change Email' }));

    expect(
      await screen.findByText('Confirm your identity with Example University to continue.'),
    ).toBeInTheDocument();
    expect(api.bindEmail).not.toHaveBeenCalled();
  });

  it('comes back confirmed, with what was typed, and sends no proof of its own', async () => {
    draft('bind_email', 'new@e2e-mail.org');
    arriveAt('/dashboard/settings?reauth=bind_email');
    renderSettings(false, true);
    const email = section('Email Address');

    expect(within(email).getByText('Identity confirmed. You can continue.')).toBeInTheDocument();
    expect(within(email).queryByRole('button', { name: /^Confirm with/ })).not.toBeInTheDocument();
    expect(email.querySelector('input[type=email]')).toHaveValue('new@e2e-mail.org');
    // Only this action is confirmed.
    expect(confirmButton(section('Set Password'))).toBeInTheDocument();
    // Read once: a reload must not confirm anything again.
    expect(window.location.search).toBe('');
    expect(window.sessionStorage.getItem('sso-reauth-draft')).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Change Email' }));

    await waitFor(() => expect(api.bindEmail).toHaveBeenCalledWith({ email: 'new@e2e-mail.org' }));
    // It held once: the next change is confirmed again.
    expect(await within(email).findByRole('button', { name: /^Confirm with/ })).toBeInTheDocument();
  });

  it('asks again after a request the gateway refused, which used the confirmation up', async () => {
    arriveAt('/dashboard/settings?reauth=bind_email');
    api.bindEmail.mockRejectedValue(
      new APIError('UNKNOWN_ERROR', 'Confirm your identity with your organization first.', 400),
    );
    renderSettings(false, true);
    const email = section('Email Address');
    fireEvent.change(email.querySelector('input[type=email]')!, {
      target: { value: 'new@e2e-mail.org' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Change Email' }));

    expect(
      await screen.findByText('Confirm your identity with your organization first.'),
    ).toBeInTheDocument();
    expect(confirmButton(email)).toBeInTheDocument();
  });

  it('keeps the confirmation when the request never reached the gateway', async () => {
    arriveAt('/dashboard/settings?reauth=bind_email');
    api.bindEmail.mockRejectedValue(new APIError('NETWORK_ERROR', 'Failed to fetch'));
    renderSettings(false, true);
    const email = section('Email Address');
    fireEvent.change(email.querySelector('input[type=email]')!, {
      target: { value: 'new@e2e-mail.org' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Change Email' }));

    await waitFor(() => expect(api.bindEmail).toHaveBeenCalledTimes(1));
    expect(await screen.findByText(/Network error/)).toBeInTheDocument();
    expect(within(email).getByText('Identity confirmed. You can continue.')).toBeInTheDocument();
  });

  it('sets a first password after confirming, with neither a password nor a code', async () => {
    arriveAt('/dashboard/settings?reauth=set_password');
    renderSettings(true, true);
    const password = section('Set Password');
    expect(within(password).getByText('Identity confirmed. You can continue.')).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText(/^New password/), { target: { value: 'Brand-New-1' } });
    fireEvent.change(screen.getByLabelText(/^Confirm new password/), {
      target: { value: 'Brand-New-1' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Set Password' }));

    await waitFor(() =>
      expect(api.updatePassword).toHaveBeenCalledWith('', 'Brand-New-1', undefined),
    );
    expect(api.sendPhoneCode).not.toHaveBeenCalled();
  });

  it('does not set a first password before the provider has confirmed', async () => {
    renderSettings(false, true);
    fireEvent.change(screen.getByLabelText(/^New password/), { target: { value: 'Brand-New-1' } });
    fireEvent.change(screen.getByLabelText(/^Confirm new password/), {
      target: { value: 'Brand-New-1' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Set Password' }));

    expect(
      await screen.findByText('Confirm your identity with Example University to continue.'),
    ).toBeInTheDocument();
    expect(api.updatePassword).not.toHaveBeenCalled();
  });

  it('ignores a confirmation the address names for an action that does not exist', () => {
    arriveAt('/dashboard/settings?reauth=transfer_everything');
    renderSettings(false, true);

    expect(screen.queryByText('Identity confirmed. You can continue.')).not.toBeInTheDocument();
    expect(window.location.search).toBe('');
  });

  it('does not restore what another account typed in this tab', () => {
    draft('bind_email', 'someone-else@e2e-mail.org', 'another-user');
    arriveAt('/dashboard/settings?reauth=bind_email');
    renderSettings(false, true);

    expect(section('Email Address').querySelector('input[type=email]')).toHaveValue(
      'carol@example.edu',
    );
  });

  it.each([
    [
      409,
      'This account has no single sign-on to confirm with.',
      'This account has no single sign-on to confirm with.',
    ],
    [503, 'raw', 'Single sign-on is unavailable right now. Use another sign-in method.'],
    [429, 'raw', 'Too many sign-in attempts. Please try again later.'],
  ])('says why it could not leave for the provider: %i', async (status, raw, shown) => {
    sso.startSsoReauth.mockRejectedValue(new APIError('USER_ALREADY_EXISTS', raw, status));
    renderSettings(false, true);
    const email = section('Email Address');

    fireEvent.click(confirmButton(email));

    expect(await within(email).findByRole('alert')).toHaveTextContent(shown);
    expect(navigateTo).not.toHaveBeenCalled();
    expect(window.sessionStorage.getItem('sso-reauth-draft')).toBeNull();
    expect(confirmButton(email)).toBeEnabled();
  });

  it('reports a round trip that failed, once, and keeps what was typed', () => {
    draft('bind_email', 'new@e2e-mail.org');
    arriveAt('/dashboard/settings?sso_error=cancelled');
    renderSettings(false, true);

    const alert = screen.getByRole('alert');
    expect(alert).toHaveTextContent('Single sign-on was cancelled.');
    expect(window.location.search).toBe('');
    expect(section('Email Address').querySelector('input[type=email]')).toHaveValue(
      'new@e2e-mail.org',
    );
    expect(screen.queryByText('Identity confirmed. You can continue.')).not.toBeInTheDocument();

    fireEvent.click(within(alert).getByRole('button', { name: 'Dismiss' }));
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('keeps the rest of the address when it takes its own parameters out', () => {
    arriveAt('/dashboard/settings?tab=security&reauth=set_password&sso_error=expired#password');
    renderSettings(false, true);

    expect(`${window.location.pathname}${window.location.search}${window.location.hash}`).toBe(
      '/dashboard/settings?tab=security#password',
    );
  });
});

describe('the single sign-on section', () => {
  const identity = (extra: Partial<SsoIdentity> = {}): SsoIdentity => ({
    id: 'idn_1',
    provider_id: 'example-univ',
    provider_name: 'Example University',
    email: 'carol@example.edu',
    linked_at: '2026-11-01T09:00:00Z',
    last_login_at: null,
    available: true,
    ...extra,
  });
  const ssoSection = () =>
    screen.getByRole('heading', { name: 'Single sign-on' }).closest('section')!;
  const querySection = () => screen.queryByRole('heading', { name: 'Single sign-on' });

  it('is absent where single sign-on is not offered and the account has no identity', async () => {
    renderSettings(false, false);

    await waitFor(() => expect(sso.listSsoIdentities).toHaveBeenCalled());
    expect(querySection()).not.toBeInTheDocument();
  });

  it('says so when single sign-on is offered and nothing is connected', async () => {
    renderSettings(false, true);

    expect(
      await within(ssoSection()).findByText('No organization account is connected.'),
    ).toBeInTheDocument();
    expect(
      within(ssoSection()).getByText('Organization accounts that can sign in to this account.'),
    ).toBeInTheDocument();
    expect(
      within(ssoSection()).getByRole('button', { name: 'Connect an SSO account' }),
    ).toBeInTheDocument();
  });

  it('lists each identity with its provider, its email and when it was connected', async () => {
    sso.listSsoIdentities.mockResolvedValue([
      identity(),
      identity({ id: 'idn_2', provider_name: 'Example Labs', email: null }),
    ]);
    renderSettings(false, true);

    const first = (await screen.findByText('Example University')).closest('li')!;
    expect(within(first).getByText('carol@example.edu')).toBeInTheDocument();
    expect(within(first).getByText(/^Connected .*2026/)).toBeInTheDocument();
    expect(within(first).queryByText('No longer available')).not.toBeInTheDocument();
    expect(screen.getByText('Example Labs').closest('li')).toBeInTheDocument();
    expect(screen.queryByText('No organization account is connected.')).not.toBeInTheDocument();
  });

  it('still shows an identity whose provider is no longer offered, and marks it', async () => {
    // Single sign-on was turned off here; the identity stays on the account.
    sso.listSsoIdentities.mockResolvedValue([identity({ available: false })]);
    renderSettings(false, false);

    const row = (await screen.findByText('Example University')).closest('li')!;
    expect(within(row).getByText('No longer available')).toBeInTheDocument();
    expect(within(row).getByRole('button', { name: /^Disconnect/ })).toBeInTheDocument();
    // Nothing answers for a new one.
    expect(
      screen.queryByRole('button', { name: 'Connect an SSO account' }),
    ).not.toBeInTheDocument();
  });

  it('disconnects an identity after the owner’s password', async () => {
    sso.listSsoIdentities.mockResolvedValueOnce([identity()]).mockResolvedValue([]);
    renderSettings(false, true);

    fireEvent.click(await screen.findByRole('button', { name: 'Disconnect Example University' }));
    const row = screen.getByText('Example University').closest('li')!;
    const disconnect = within(row).getByRole('button', { name: 'Disconnect' });
    expect(disconnect).toBeDisabled();
    expect(sso.unlinkSsoIdentity).not.toHaveBeenCalled();

    fireEvent.change(within(row).getByLabelText(/^Current password/), {
      target: { value: 'Secret-1' },
    });
    fireEvent.click(disconnect);

    await waitFor(() =>
      expect(sso.unlinkSsoIdentity).toHaveBeenCalledExactlyOnceWith('idn_1', {
        password: 'Secret-1',
      }),
    );
    expect(await screen.findByText('No organization account is connected.')).toBeInTheDocument();
    expect(toast.success).toHaveBeenCalledWith('Single sign-on disconnected.');
    // How the account confirms its next action may have changed with it.
    expect(refreshUser).toHaveBeenCalled();
    expect(api.sendPhoneCode).not.toHaveBeenCalled();
  });

  it('can be backed out of', async () => {
    sso.listSsoIdentities.mockResolvedValue([identity()]);
    renderSettings(false, true);
    fireEvent.click(await screen.findByRole('button', { name: 'Disconnect Example University' }));

    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));

    expect(screen.queryByLabelText(/^Current password/, { selector: 'li input' })).toBeNull();
    expect(screen.getByRole('button', { name: 'Disconnect Example University' })).toBeEnabled();
    expect(sso.unlinkSsoIdentity).not.toHaveBeenCalled();
  });

  it('explains that the only way to sign in cannot be disconnected', async () => {
    sso.listSsoIdentities.mockResolvedValue([identity()]);
    // A second refusal has the same status: the code beside the sentence tells them apart.
    sso.unlinkSsoIdentity.mockRejectedValue(
      new APIError('USER_ALREADY_EXISTS', 'Whatever the gateway says now.', 409, {
        refusal: 'last_sign_in_method',
      }),
    );
    renderSettings(false, true);
    fireEvent.click(await screen.findByRole('button', { name: 'Disconnect Example University' }));
    const row = screen.getByText('Example University').closest('li')!;
    fireEvent.change(within(row).getByLabelText(/^Current password/), {
      target: { value: 'Secret-1' },
    });
    fireEvent.click(within(row).getByRole('button', { name: 'Disconnect' }));

    expect(await within(row).findByRole('alert')).toHaveTextContent(
      'This is the only way to sign in to this account. Set a password before disconnecting it.',
    );
    expect(screen.getByText('Example University')).toBeInTheDocument();
  });

  it('says that the single sign-on of the organization of a member cannot be disconnected', async () => {
    sso.listSsoIdentities.mockResolvedValue([identity()]);
    // By its code: a sentence the gateway changed, or translated, reads the same.
    sso.unlinkSsoIdentity.mockRejectedValue(
      new APIError('USER_ALREADY_EXISTS', 'Ce SSO appartient à votre organisation.', 409, {
        refusal: 'organization_identity',
      }),
    );
    renderSettings(false, true);
    fireEvent.click(await screen.findByRole('button', { name: 'Disconnect Example University' }));
    const row = screen.getByText('Example University').closest('li')!;
    fireEvent.change(within(row).getByLabelText(/^Current password/), {
      target: { value: 'Secret-1' },
    });
    fireEvent.click(within(row).getByRole('button', { name: 'Disconnect' }));

    const alert = await within(row).findByRole('alert');
    expect(alert).toHaveTextContent(
      'This single sign-on belongs to your organization and cannot be disconnected.',
    );
    // Not the other refusal with the same status: this account has a password.
    expect(alert).not.toHaveTextContent('only way to sign in');
    expect(alert).not.toHaveTextContent('Set a password');
  });

  it('shows the sentence of the gateway for a conflict it does not know, never a guess', async () => {
    sso.listSsoIdentities.mockResolvedValue([identity()]);
    sso.unlinkSsoIdentity.mockRejectedValue(
      new APIError('USER_ALREADY_EXISTS', 'A rule of a later release.', 409),
    );
    renderSettings(false, true);
    fireEvent.click(await screen.findByRole('button', { name: 'Disconnect Example University' }));
    const row = screen.getByText('Example University').closest('li')!;
    fireEvent.change(within(row).getByLabelText(/^Current password/), {
      target: { value: 'Secret-1' },
    });
    fireEvent.click(within(row).getByRole('button', { name: 'Disconnect' }));

    expect(await within(row).findByRole('alert')).toHaveTextContent('A rule of a later release.');
  });

  it('shows the gateway’s reason for any other refusal', async () => {
    sso.listSsoIdentities.mockResolvedValue([identity()]);
    sso.unlinkSsoIdentity.mockRejectedValue(
      new APIError('UNKNOWN_ERROR', 'Current password is incorrect.', 400),
    );
    renderSettings(false, true);
    fireEvent.click(await screen.findByRole('button', { name: 'Disconnect Example University' }));
    const row = screen.getByText('Example University').closest('li')!;
    fireEvent.change(within(row).getByLabelText(/^Current password/), { target: { value: 'no' } });
    fireEvent.click(within(row).getByRole('button', { name: 'Disconnect' }));

    expect(await within(row).findByRole('alert')).toHaveTextContent(
      'Current password is incorrect.',
    );
  });

  it('connects another identity: the email, the owner’s password, then the provider', async () => {
    renderSettings(false, true);
    fireEvent.click(await screen.findByRole('button', { name: 'Connect an SSO account' }));
    const section = ssoSection();
    fireEvent.change(within(section).getByLabelText('Work or school email'), {
      target: { value: ' carol@example.edu ' },
    });

    fireEvent.click(within(section).getByRole('button', { name: 'Continue' }));
    expect(
      await within(section).findByText('Enter your current password to confirm this change.'),
    ).toBeInTheDocument();
    expect(sso.linkSsoIdentity).not.toHaveBeenCalled();

    fireEvent.change(within(section).getByLabelText(/^Current password/), {
      target: { value: 'Secret-1' },
    });
    fireEvent.click(within(section).getByRole('button', { name: 'Continue' }));

    await waitFor(() =>
      expect(navigateTo).toHaveBeenCalledWith('https://idp.example.edu/authorize?state=link'),
    );
    expect(sso.linkSsoIdentity).toHaveBeenCalledExactlyOnceWith({
      email: 'carol@example.edu',
      returnTo: '/dashboard/settings',
      password: 'Secret-1',
    });
  });

  it('says before the action that the account then signs in through single sign-on only', async () => {
    // A password account with a school address: linking makes it a member.
    sso.onlyProvider = { id: 'example-univ', name: 'Example University' };
    renderSettings(false, true);
    fireEvent.click(await screen.findByRole('button', { name: 'Connect an SSO account' }));
    const section = ssoSection();

    // A warning of its own, which the reader meets before the fields: not a line
    // of small print between the last field and the button.
    const sentence = within(section).getByRole('note');
    expect(sentence).toHaveTextContent(
      'After you connect it, this account signs in through single sign-on only. Its password is removed.',
    );
    const email = within(section).getByLabelText('Work or school email');
    const action = within(section).getByRole('button', { name: 'Continue' });
    for (const later of [email, action]) {
      expect(
        sentence.compareDocumentPosition(later) & Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
    }
    // The form is the one it always is.
    expect(within(section).getByLabelText('Work or school email')).toBeInTheDocument();
    expect(within(section).getByLabelText(/^Current password/)).toBeInTheDocument();
  });

  it('says nothing of the password to an account that keeps it', async () => {
    renderSettings(false, true);
    fireEvent.click(await screen.findByRole('button', { name: 'Connect an SSO account' }));

    expect(within(ssoSection()).getByLabelText('Work or school email')).toBeInTheDocument();
    expect(screen.queryByText(/Its password is removed/)).not.toBeInTheDocument();
  });

  it('offers no link while it does not know what a link takes away', async () => {
    // The read of the identities failed: the page cannot say whether the
    // account would lose its password, so it does not offer the link.
    sso.onlyProvider = { id: 'example-univ', name: 'Example University' };
    sso.readSsoIdentities.mockRejectedValue(new Error('gateway busy'));
    renderSettings(false, true);

    await waitFor(() => expect(sso.readSsoIdentities).toHaveBeenCalled());
    expect(await screen.findByRole('heading', { name: 'Single sign-on' })).toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: 'Connect an SSO account' }),
    ).not.toBeInTheDocument();
    expect(screen.queryByLabelText('Work or school email')).not.toBeInTheDocument();
  });

  it('says nothing of it before the form is open', async () => {
    sso.onlyProvider = { id: 'example-univ', name: 'Example University' };
    renderSettings(false, true);

    expect(
      await screen.findByRole('button', { name: 'Connect an SSO account' }),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Its password is removed/)).not.toBeInTheDocument();
  });

  it('says so when no provider answers for the email', async () => {
    sso.linkSsoIdentity.mockResolvedValue(null);
    renderSettings(false, true);
    fireEvent.click(await screen.findByRole('button', { name: 'Connect an SSO account' }));
    const section = ssoSection();
    fireEvent.change(within(section).getByLabelText('Work or school email'), {
      target: { value: 'carol@nowhere.test' },
    });
    fireEvent.change(within(section).getByLabelText(/^Current password/), {
      target: { value: 'Secret-1' },
    });
    fireEvent.click(within(section).getByRole('button', { name: 'Continue' }));

    expect(await within(section).findByRole('alert')).toHaveTextContent(
      'Your organization has not set up single sign-on here. Use another sign-in method.',
    );
    expect(navigateTo).not.toHaveBeenCalled();
    expect(within(section).getByRole('button', { name: 'Continue' })).toBeEnabled();
  });

  it('asks for a real address before asking the gateway', async () => {
    renderSettings(false, true);
    fireEvent.click(await screen.findByRole('button', { name: 'Connect an SSO account' }));
    const section = ssoSection();
    fireEvent.change(within(section).getByLabelText('Work or school email'), {
      target: { value: 'carol' },
    });
    fireEvent.click(within(section).getByRole('button', { name: 'Continue' }));

    expect(
      await within(section).findByText('Please enter a valid email address'),
    ).toBeInTheDocument();
    expect(sso.linkSsoIdentity).not.toHaveBeenCalled();
  });

  it('confirms a newly connected identity when the provider sends the browser back', async () => {
    sso.listSsoIdentities.mockResolvedValue([identity()]);
    arriveAt('/dashboard/settings?sso_linked=1');
    renderSettings(false, true);

    expect(await screen.findByText('Example University')).toBeInTheDocument();
    expect(toast.success).toHaveBeenCalledExactlyOnceWith('Single sign-on connected.');
    expect(window.location.search).toBe('');
  });

  it('reports why connecting failed', async () => {
    arriveAt('/dashboard/settings?sso_error=identity_in_use');
    renderSettings(false, true);

    expect(screen.getByRole('alert')).toHaveTextContent(
      'This organization account is already connected to another account.',
    );
    expect(toast.success).not.toHaveBeenCalled();
  });

  it('says to sign in to the account that already has the organization email', async () => {
    arriveAt('/dashboard/settings?sso_error=email_in_use');
    renderSettings(false, true);

    expect(screen.getByRole('alert')).toHaveTextContent(
      'The email of this organization account already belongs to another account here. Sign in to that account to connect it.',
    );
    expect(toast.success).not.toHaveBeenCalled();
  });

  // A verification code does not confirm these two actions.
  describe('for an account with a phone and no password', () => {
    beforeEach(() => {
      user = {
        ...user,
        email: null,
        phone: '+8613812345678',
        phone_verified: true,
        has_password: false,
        sso_reauth_provider: null,
      };
      sso.listSsoIdentities.mockResolvedValue([identity()]);
    });

    it('asks for a password first, and offers neither action', async () => {
      renderSettings(true, true);

      expect(await screen.findByText('Example University')).toBeInTheDocument();
      const section = ssoSection();
      expect(
        within(section).getByText('Set a password before changing single sign-on.'),
      ).toBeInTheDocument();
      expect(within(section).queryByRole('button', { name: /^Disconnect/ })).toBeNull();
      expect(within(section).queryByRole('button', { name: 'Connect an SSO account' })).toBeNull();
      // No code is asked for here, whatever the other sections do.
      expect(section.querySelector('input[inputmode=numeric]')).toBeNull();
      expect(within(section).queryByRole('button', { name: 'Send verification code' })).toBeNull();
    });
  });

  describe('for an account that signs in only through its provider', () => {
    const PROVIDER = { id: 'example-univ', name: 'Example University' };
    beforeEach(() => {
      user = {
        id: 'sso-user',
        email: 'carol@example.edu',
        role: 'free',
        is_admin: false,
        has_password: false,
        sso_reauth_provider: PROVIDER,
      };
      sso.listSsoIdentities.mockResolvedValue([
        identity(),
        identity({ id: 'idn_2', provider_name: 'Example Labs', email: 'carol@labs.example' }),
      ]);
    });

    it('leaves for the provider before disconnecting, remembering which identity', async () => {
      renderSettings(false, true);
      fireEvent.click(await screen.findByRole('button', { name: 'Disconnect Example Labs' }));
      const row = screen.getByText('Example Labs').closest('li')!;
      expect(within(row).queryByLabelText(/^Current password/)).not.toBeInTheDocument();
      expect(within(row).getByRole('button', { name: 'Disconnect' })).toBeDisabled();

      fireEvent.click(within(row).getByRole('button', { name: 'Confirm with Example University' }));

      await waitFor(() => expect(navigateTo).toHaveBeenCalled());
      expect(sso.startSsoReauth).toHaveBeenCalledExactlyOnceWith(
        'unlink_sso',
        '/dashboard/settings',
      );
      expect(JSON.parse(window.sessionStorage.getItem('sso-reauth-draft')!)).toMatchObject({
        purpose: 'unlink_sso',
        value: 'idn_2',
      });
      expect(sso.unlinkSsoIdentity).not.toHaveBeenCalled();
    });

    it('does not tell a member of an organization to set a password, which it cannot', async () => {
      user = { ...user, sso_only: true };
      sso.listSsoIdentities.mockResolvedValue([identity()]);
      renderSettings(false, true);

      expect(
        await screen.findByText(
          'This account belongs to an organization. It signs in through single sign-on only.',
        ),
      ).toBeInTheDocument();
      expect(screen.queryByText(/Set a password before disconnecting it/)).not.toBeInTheDocument();
    });

    it('does not offer to disconnect the only way in, and sends nobody to the provider for it', async () => {
      // No password, no phone, one identity: the gateway would refuse it.
      sso.listSsoIdentities.mockResolvedValue([identity()]);
      renderSettings(false, true);

      expect(await screen.findByText('Example University')).toBeInTheDocument();
      const section = ssoSection();
      expect(
        within(section).getByText(
          'This is the only way to sign in to this account. Set a password before disconnecting it.',
        ),
      ).toBeInTheDocument();
      expect(within(section).queryByRole('button', { name: /^Disconnect/ })).toBeNull();
      // Another identity can still be connected.
      expect(
        within(section).getByRole('button', { name: 'Connect an SSO account' }),
      ).toBeInTheDocument();
      expect(sso.startSsoReauth).not.toHaveBeenCalled();
    });

    it('comes back to the same identity, confirmed, and disconnects it without a password', async () => {
      window.sessionStorage.setItem(
        'sso-reauth-draft',
        JSON.stringify({
          purpose: 'unlink_sso',
          userId: 'sso-user',
          value: 'idn_2',
          savedAt: Date.now(),
        }),
      );
      arriveAt('/dashboard/settings?reauth=unlink_sso');
      renderSettings(false, true);

      const row = (await screen.findByText('Example Labs')).closest('li')!;
      expect(within(row).getByText('Identity confirmed. You can continue.')).toBeInTheDocument();
      // Only the one it was left for is open.
      expect(
        screen.getByRole('button', { name: 'Disconnect Example University' }),
      ).toBeInTheDocument();

      fireEvent.click(within(row).getByRole('button', { name: 'Disconnect' }));

      await waitFor(() =>
        expect(sso.unlinkSsoIdentity).toHaveBeenCalledExactlyOnceWith('idn_2', {}),
      );
    });

    it('comes back to the connect form with the email it left, and sends no password', async () => {
      window.sessionStorage.setItem(
        'sso-reauth-draft',
        JSON.stringify({
          purpose: 'link_sso',
          userId: 'sso-user',
          value: 'carol@other.example',
          savedAt: Date.now(),
        }),
      );
      arriveAt('/dashboard/settings?reauth=link_sso');
      renderSettings(false, true);
      const section = ssoSection();

      // The form is open again once the identities of the account are read.
      expect(await within(section).findByLabelText('Work or school email')).toHaveValue(
        'carol@other.example',
      );
      expect(
        within(section).getByText('Identity confirmed. You can continue.'),
      ).toBeInTheDocument();
      expect(within(section).queryByLabelText(/^Current password/)).not.toBeInTheDocument();

      fireEvent.click(within(section).getByRole('button', { name: 'Continue' }));

      await waitFor(() =>
        expect(sso.linkSsoIdentity).toHaveBeenCalledExactlyOnceWith({
          email: 'carol@other.example',
          returnTo: '/dashboard/settings',
        }),
      );
      await waitFor(() => expect(navigateTo).toHaveBeenCalled());
    });

    it('keeps the confirmation when no provider answers: the gateway did not take it', async () => {
      window.sessionStorage.setItem(
        'sso-reauth-draft',
        JSON.stringify({
          purpose: 'link_sso',
          userId: 'sso-user',
          value: 'carol@nowhere.test',
          savedAt: Date.now(),
        }),
      );
      arriveAt('/dashboard/settings?reauth=link_sso');
      sso.linkSsoIdentity.mockResolvedValue(null);
      renderSettings(false, true);
      const section = ssoSection();

      fireEvent.click(await within(section).findByRole('button', { name: 'Continue' }));

      expect(await within(section).findByRole('alert')).toHaveTextContent(
        'Your organization has not set up single sign-on here. Use another sign-in method.',
      );
      expect(navigateTo).not.toHaveBeenCalled();
      // Still confirmed: another address goes out without a trip to the provider.
      expect(
        within(section).getByText('Identity confirmed. You can continue.'),
      ).toBeInTheDocument();
      sso.linkSsoIdentity.mockResolvedValue('https://idp.example.edu/authorize?state=link');
      fireEvent.change(within(section).getByLabelText('Work or school email'), {
        target: { value: 'carol@other.example' },
      });
      fireEvent.click(within(section).getByRole('button', { name: 'Continue' }));

      await waitFor(() => expect(navigateTo).toHaveBeenCalled());
      expect(sso.linkSsoIdentity).toHaveBeenLastCalledWith({
        email: 'carol@other.example',
        returnTo: '/dashboard/settings',
      });
    });

    // A link someone was sent can name a confirmation; only the gateway holds one.
    it('opens nothing for an address that names a confirmation this tab did not leave for', async () => {
      arriveAt('/dashboard/settings?reauth=link_sso');
      renderSettings(false, true);
      const section = ssoSection();

      expect(within(section).queryByLabelText('Work or school email')).not.toBeInTheDocument();

      // Opened by hand it reads as confirmed: the gateway decides whether it holds.
      fireEvent.click(await screen.findByRole('button', { name: 'Connect an SSO account' }));
      expect(
        within(section).getByText('Identity confirmed. You can continue.'),
      ).toBeInTheDocument();
    });

    it('does not connect before the provider has confirmed', async () => {
      renderSettings(false, true);
      fireEvent.click(await screen.findByRole('button', { name: 'Connect an SSO account' }));
      const section = ssoSection();
      fireEvent.change(within(section).getByLabelText('Work or school email'), {
        target: { value: 'carol@other.example' },
      });
      fireEvent.click(within(section).getByRole('button', { name: 'Continue' }));

      expect(
        await within(section).findByText(
          'Confirm your identity with Example University to continue.',
        ),
      ).toBeInTheDocument();
      expect(sso.linkSsoIdentity).not.toHaveBeenCalled();
    });
  });
});
