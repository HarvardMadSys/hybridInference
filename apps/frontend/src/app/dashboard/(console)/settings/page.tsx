'use client';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useForm } from 'react-hook-form';
import { zodResolver } from '@hookform/resolvers/zod';
import { z } from 'zod';
import { useAccountToast } from '@/lib/hooks/useAccountToast';
import { updatePassword, updateProfile } from '@/lib/api/user';
import { createAuthSchemas, ProfileUpdateData } from '@/lib/schemas/auth';
import { getErrorMessage } from '@/lib/utils/errors';
import { fill } from '@/lib/utils/interpolate';
import { Button } from '@/components/ui/Button';
import { InputField } from '@/components/ui/InputField';
import { LanguagePicker } from '@/components/ui/LanguagePicker';
import { cropImageToDataUrl, UserAvatar } from '@/components/ui/UserAvatar';
import { ProtectedRoute } from '@/components/features/auth/ProtectedRoute';
import { useAuth } from '@/components/providers';
import { useSiteConfig } from '@/components/providers/SiteConfigProvider';
import { useT, type Translate } from '@/components/providers/useT';
import { EmailBindForm } from '@/components/auth/EmailBindForm';
import { PhoneAuthForm } from '@/components/auth/PhoneAuthForm';
import { PhoneUnbind } from '@/components/auth/PhoneUnbind';
import { ssoErrorMessage } from '@/components/auth/ssoMessages';
import { DangerZone } from '@/components/features/auth/DeleteAccount';
import {
  TWO_FACTOR_ANCHOR,
  TwoFactorSettings,
  useShowTwoFactorSettings,
} from '@/components/features/twoFactor/TwoFactorSettings';
import { isCompleteCode, OwnerPhoneCode } from '@/components/features/auth/OwnerPhoneCode';
import { SsoIdentitiesPanel, useSsoIdentities } from '@/components/features/auth/SsoIdentities';
import {
  SsoReauthConfirm,
  SsoReauthProvider,
  ssoReauthRequired,
  useSsoReauth,
  useSsoReturn,
  type SsoReturn,
} from '@/components/features/auth/SsoReauth';
import type { SsoReauthPurpose } from '@/lib/api/sso';

function createPasswordSchema(requireOldPassword: boolean, t: Translate) {
  return z
    .object({
      oldPassword: requireOldPassword
        ? z.string().min(1, t('settings.password.current_required', 'Current password is required'))
        : z.string().optional(),
      newPassword: z
        .string()
        .min(8, t('auth.validation.password_min', 'Password must be at least 8 characters'))
        .regex(
          /[A-Z]/,
          t(
            'auth.validation.password_upper',
            'Password must contain at least one uppercase letter',
          ),
        )
        .regex(
          /[a-z]/,
          t(
            'auth.validation.password_lower',
            'Password must contain at least one lowercase letter',
          ),
        )
        .regex(
          /[0-9]/,
          t('auth.validation.password_number', 'Password must contain at least one number'),
        ),
      confirmPassword: z.string(),
    })
    .refine((data) => data.newPassword === data.confirmPassword, {
      message: t('auth.validation.passwords_differ', 'Passwords do not match'),
      path: ['confirmPassword'],
    });
}

type ChangePasswordFormData = z.infer<ReturnType<typeof createPasswordSchema>>;

/**
 * The section each action confirmed at an identity provider lives in, so that
 * the page it comes back to can be scrolled there. Deleting the account has
 * none: its dialog opens over the page.
 */
const SECTION_OF_PURPOSE: Partial<Record<SsoReauthPurpose, string>> = {
  bind_email: 'settings-email',
  bind_phone: 'settings-phone',
  unbind_phone: 'settings-phone',
  set_password: 'settings-password',
  link_sso: 'settings-sso',
  unlink_sso: 'settings-sso',
};

function SettingsSection({
  id,
  title,
  description,
  tone = 'default',
  children,
}: {
  id?: string;
  title: React.ReactNode;
  description: React.ReactNode;
  tone?: 'default' | 'danger';
  children: React.ReactNode;
}) {
  return (
    <section
      id={id}
      className={
        tone === 'danger'
          ? 'rounded-xl border border-red-200/80 bg-white p-4 shadow-sm sm:p-6'
          : 'rounded-xl bg-white p-4 shadow-sm ring-1 ring-gray-200 sm:p-6'
      }
    >
      <div className="grid grid-cols-1 gap-6 md:grid-cols-3 md:gap-8">
        <div className="md:col-span-1">
          <h2
            className={
              tone === 'danger'
                ? 'text-base font-semibold text-red-700'
                : 'text-base font-semibold text-gray-900'
            }
          >
            {title}
          </h2>
          <p className="mt-1 text-sm leading-relaxed text-gray-600">{description}</p>
        </div>
        <div className="md:col-span-2">{children}</div>
      </div>
    </section>
  );
}

/**
 * The page reads how a round trip to an identity provider came back -- an
 * action confirmed, an identity linked, or a failure -- before it draws the
 * sections, so that each of them finds its own part of the answer.
 */
function SettingsContent() {
  const { state } = useAuth();
  const ssoReturn = useSsoReturn(state.user?.id ?? null);
  return (
    <SsoReauthProvider value={ssoReturn.reauth}>
      <SettingsSections ssoReturn={ssoReturn} />
    </SsoReauthProvider>
  );
}

function SettingsSections({ ssoReturn }: { ssoReturn: SsoReturn }) {
  const toast = useAccountToast();
  const { state, refreshUser } = useAuth();
  // The forms below wait for the profile and have no use for whether it was read.
  const reloadProfile = useCallback(async () => {
    await refreshUser();
  }, [refreshUser]);
  const { branding, features, sso } = useSiteConfig();
  const t = useT();
  const hasPassword = state.user?.has_password !== false;
  const ssoOnly = state.user?.sso_only === true;
  // An account with no password and no phone confirms at its identity provider.
  const passwordReauth = useSsoReauth('set_password');
  const phoneBindReauth = useSsoReauth('bind_phone');
  const phoneUnbindReauth = useSsoReauth('unbind_phone');
  const ssoIdentities = useSsoIdentities(state.user?.id ?? null);
  const [ssoError, setSsoError] = useState(ssoReturn.error);
  const showTwoFactor = useShowTwoFactorSettings();
  const [profileLoading, setProfileLoading] = useState(false);
  const [profileError, setProfileError] = useState<string | null>(null);
  const [profileSuccess, setProfileSuccess] = useState<string | null>(null);
  const [avatarDraft, setAvatarDraft] = useState<string | null>(state.user?.avatar_url ?? null);
  const [avatarSaving, setAvatarSaving] = useState(false);
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  const [passwordLoading, setPasswordLoading] = useState(false);
  const [passwordError, setPasswordError] = useState<string | null>(null);
  const [passwordSuccess, setPasswordSuccess] = useState<string | null>(null);
  // A first password is confirmed with a code sent to the account's phone.
  const [setPasswordCode, setSetPasswordCode] = useState('');
  const verifiedPhone = state.user?.phone_verified ? (state.user.phone ?? null) : null;

  const passwordSchema = useMemo(() => createPasswordSchema(hasPassword, t), [hasPassword, t]);
  const profileUpdateSchema = useMemo(() => createAuthSchemas(t).profileUpdateSchema, [t]);
  const passwordForm = useForm<ChangePasswordFormData>({
    resolver: zodResolver(passwordSchema),
  });

  const profileForm = useForm<ProfileUpdateData>({
    resolver: zodResolver(profileUpdateSchema),
    defaultValues: { userName: state.user?.user_name || '' },
  });

  useEffect(() => {
    profileForm.reset({ userName: state.user?.user_name || '' });
  }, [profileForm, state.user?.user_name]);

  useEffect(() => {
    setAvatarDraft(state.user?.avatar_url ?? null);
  }, [state.user?.avatar_url]);

  // What the round trip came back with is fixed when the page loads: said
  // once, and the action it confirmed brought into view.
  const { linked, reauth: arrival } = ssoReturn;
  const [arrivedFor] = useState(arrival.confirmed);
  const arrivalShown = useRef(false);
  useEffect(() => {
    if (arrivalShown.current) return;
    arrivalShown.current = true;
    if (linked) toast.success(t('settings.sso.connected_toast', 'Single sign-on connected.'));
    const section = arrivedFor ? SECTION_OF_PURPOSE[arrivedFor] : undefined;
    // Not every environment scrolls: the page is still right where it is.
    if (section) document.getElementById(section)?.scrollIntoView?.({ block: 'center' });
  }, [linked, arrivedFor, toast, t]);

  const handleAvatarChange = async (nextAvatar: string | null) => {
    setAvatarDraft(nextAvatar);
    setAvatarSaving(true);
    setProfileError(null);
    setProfileSuccess(null);
    try {
      await updateProfile({ avatar_url: nextAvatar ?? '' }).catch((err) => {
        // Not saved: show the stored portrait again.
        setAvatarDraft(state.user?.avatar_url ?? null);
        throw err;
      });
      await refreshUser();
      setProfileSuccess(t('settings.portrait.updated', 'Portrait updated successfully.'));
      toast.success(t('settings.portrait.updated_toast', 'Portrait updated!'));
    } catch (err) {
      const errorMsg = getErrorMessage(err);
      setProfileError(errorMsg);
      toast.error(errorMsg);
    } finally {
      setAvatarSaving(false);
    }
  };

  const handleFileSelect = async (event: React.ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    event.target.value = '';
    if (!file) return;
    try {
      const dataUrl = await cropImageToDataUrl(file, 128, t);
      await handleAvatarChange(dataUrl);
    } catch (err) {
      const errorMsg = getErrorMessage(err);
      setProfileError(errorMsg);
      toast.error(errorMsg);
    }
  };

  const onProfileSubmit = async (data: ProfileUpdateData) => {
    setProfileLoading(true);
    setProfileError(null);
    setProfileSuccess(null);

    try {
      await updateProfile({ user_name: data.userName?.trim() });
      await refreshUser();
      setProfileSuccess(t('settings.username.updated', 'Nickname updated successfully.'));
      toast.success(t('settings.username.updated_toast', 'Nickname updated successfully!'));
    } catch (err) {
      const errorMsg = getErrorMessage(err);
      setProfileError(errorMsg);
      toast.error(errorMsg);
    } finally {
      setProfileLoading(false);
    }
  };

  const onPasswordSubmit = async (data: ChangePasswordFormData) => {
    // A first password is confirmed at the identity provider, or with a code.
    const firstByProvider = hasPassword ? null : passwordReauth;
    if (firstByProvider) {
      if (!firstByProvider.confirmed) {
        setPasswordError(ssoReauthRequired(t, firstByProvider.provider));
        return;
      }
    } else if (!hasPassword && !isCompleteCode(setPasswordCode)) {
      setPasswordError(
        t('settings.password.code_required', 'Enter the verification code sent to your phone.'),
      );
      return;
    }
    setPasswordLoading(true);
    setPasswordError(null);
    setPasswordSuccess(null);

    try {
      const result = await updatePassword(
        data.oldPassword || '',
        data.newPassword,
        // Confirmed at the identity provider, the request carries no code either.
        hasPassword || firstByProvider ? undefined : setPasswordCode,
      );
      firstByProvider?.settle();
      setSetPasswordCode('');
      await refreshUser();
      setPasswordSuccess(result.message);
      toast.success(
        hasPassword
          ? t('settings.password.updated_toast', 'Password updated successfully!')
          : t('settings.password.set_toast', 'Password set successfully!'),
      );
      passwordForm.reset();
    } catch (err) {
      firstByProvider?.settle(err);
      const errorMsg = getErrorMessage(err);
      setPasswordError(errorMsg);
      toast.error(errorMsg);
    } finally {
      setPasswordLoading(false);
    }
  };

  return (
    <div className="w-full max-w-4xl space-y-6">
      <div className="flex items-start justify-between border-b border-gray-200 pb-5">
        <div>
          <h1 className="text-2xl font-bold tracking-tight text-gray-900">
            {t('settings.title', 'Account Settings')}
          </h1>
          <p className="mt-1 text-sm text-gray-600">
            {t('settings.subtitle', 'Manage your profile, sign-in methods, and account security')}
          </p>
        </div>
        <div className="flex items-center gap-3">
          {branding.docsUrl && (
            <a
              href={branding.docsUrl}
              target="_blank"
              rel="noopener noreferrer"
              className="inline-flex items-center rounded-md bg-white px-3.5 py-2 text-sm font-medium text-gray-700 shadow-sm ring-1 ring-inset ring-gray-300 hover:bg-gray-50"
            >
              {t('dashboard.docs_link', 'Docs')}
            </a>
          )}
        </div>
      </div>

      {ssoError && (
        <div
          role="alert"
          className="flex items-start justify-between gap-3 rounded-md border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700"
        >
          <span>{ssoErrorMessage(t, ssoError)}</span>
          <button
            type="button"
            className="shrink-0 font-medium text-red-700 underline-offset-2 hover:underline"
            onClick={() => setSsoError(null)}
          >
            {t('settings.sso.dismiss_error', 'Dismiss')}
          </button>
        </div>
      )}

      <SettingsSection
        title={t('settings.language.title', 'Language')}
        description={t(
          'settings.language.description',
          'The language of this console. Your choice is saved to your account and follows you to other browsers.',
        )}
      >
        <LanguagePicker />
      </SettingsSection>

      <SettingsSection
        title={t('settings.username.title', 'Change Nickname')}
        description={t(
          'settings.username.description',
          'Shown on your dashboard and admin request views. Changing your nickname does not change how you log in.',
        )}
      >
        <form onSubmit={profileForm.handleSubmit(onProfileSubmit)} className="space-y-5">
          {profileError && (
            <div className="rounded-md border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700">
              {profileError}
            </div>
          )}
          {profileSuccess && (
            <div className="rounded-md border border-green-200 bg-green-50 px-4 py-3 text-sm text-green-700">
              {profileSuccess}
            </div>
          )}

          <div className="flex flex-wrap items-center justify-between gap-4 border-b border-gray-100 pb-5">
            <div className="flex min-w-0 flex-1 items-center gap-4">
              <UserAvatar
                user={{
                  ...state.user,
                  user_name: profileForm.watch('userName') || state.user?.user_name,
                }}
                avatarUrl={avatarDraft}
                size="lg"
              />
              <div className="min-w-0">
                <div className="text-sm font-medium text-gray-900">
                  {t('settings.portrait.label', 'Portrait')}
                </div>
                <p className="text-xs text-gray-500">
                  {t(
                    'settings.portrait.hint',
                    'PNG, JPEG, or WebP up to 8 MB. Defaults to your initials.',
                  )}
                </p>
              </div>
            </div>
            <div className="flex items-center gap-2">
              <input
                ref={fileInputRef}
                type="file"
                accept="image/png,image/jpeg,image/webp"
                className="hidden"
                onChange={handleFileSelect}
              />
              <Button
                type="button"
                variant="secondary"
                size="sm"
                disabled={avatarSaving}
                onClick={() => fileInputRef.current?.click()}
              >
                {t('settings.portrait.upload', 'Upload photo')}
              </Button>
              {avatarDraft && (
                <Button
                  type="button"
                  variant="subtle"
                  size="sm"
                  disabled={avatarSaving}
                  onClick={() => handleAvatarChange(null)}
                >
                  {t('settings.portrait.remove', 'Remove')}
                </Button>
              )}
            </div>
          </div>

          <InputField
            label={t('settings.username.label', 'Nickname')}
            type="text"
            autoComplete="nickname"
            hint={t('settings.username.hint', 'Use 2-50 characters.')}
            error={profileForm.formState.errors.userName?.message}
            {...profileForm.register('userName')}
          />

          <div className="flex justify-end">
            <Button type="submit" isLoading={profileLoading}>
              {t('settings.username.submit', 'Update nickname')}
            </Button>
          </div>
        </form>
      </SettingsSection>

      <SettingsSection
        id="settings-email"
        title={t('settings.email.title', 'Email Address')}
        description={
          ssoOnly
            ? t(
                'settings.email.description_member',
                'Managed by your organization. It cannot be changed.',
              )
            : state.user?.email && state.user.email_verified
              ? t(
                  'settings.email.description_bound',
                  'Your verified email address for signing in and receiving account notifications.',
                )
              : state.user?.email
                ? t(
                    'settings.email.description_unverified',
                    'The email address you sign in with. Verify it to receive account notifications.',
                  )
                : t(
                    'settings.email.description_unbound',
                    'Bind an email address to receive notifications and sign in with email.',
                  )
        }
      >
        {/* The address of a member is in the domains of its organization, and
            its membership rests on it: the gateway refuses a change. */}
        {ssoOnly ? (
          <div className="rounded-lg border border-gray-200 bg-gray-50/70 px-4 py-3">
            <span className="text-sm font-medium text-gray-900">{state.user?.email}</span>
          </div>
        ) : (
          <EmailBindForm
            currentEmail={state.user?.email}
            currentEmailVerified={state.user?.email_verified ?? false}
            hasPassword={hasPassword}
            phone={state.user?.phone_verified ? state.user.phone : null}
            onSuccess={reloadProfile}
          />
        )}
      </SettingsSection>

      {features.phoneAuth && (
        <SettingsSection
          id="settings-phone"
          title={t('auth.phone.settings_title', 'Mobile Number')}
          description={t(
            'auth.phone.bind_hint',
            'Bind a mobile number to log in to this account with a verification code.',
          )}
        >
          {state.user?.phone_verified ? (
            <div className="space-y-3">
              <div className="flex items-center justify-between rounded-lg border border-gray-200 bg-gray-50/70 px-4 py-3">
                <span className="text-sm font-medium text-gray-900">
                  {fill(t('auth.phone.bound_number', 'Verified mobile number: {phone}'), {
                    phone: state.user.phone ?? '',
                  })}
                </span>
                <span className="inline-flex items-center rounded-full bg-emerald-50 px-2.5 py-0.5 text-xs font-medium text-emerald-700 ring-1 ring-inset ring-emerald-600/20">
                  {t('settings.phone.verified', 'Verified')}
                </span>
              </div>
              <PhoneUnbind
                hasPassword={hasPassword}
                reauth={phoneUnbindReauth}
                onSuccess={async () => {
                  await reloadProfile();
                  toast.success(
                    t(
                      'auth.phone.unbind_success',
                      'Mobile number removed. Every other device was signed out.',
                    ),
                  );
                }}
              />
            </div>
          ) : (
            <PhoneAuthForm
              purpose="bind"
              hasPassword={hasPassword}
              reauth={phoneBindReauth}
              onSuccess={reloadProfile}
            />
          )}
        </SettingsSection>
      )}

      {(ssoIdentities.identities.length > 0 || sso.enabled) && (
        <SettingsSection
          id="settings-sso"
          title={t('settings.sso.title', 'Single sign-on')}
          description={t(
            'settings.sso.description',
            'Organization accounts that can sign in to this account.',
          )}
        >
          <SsoIdentitiesPanel {...ssoIdentities} />
        </SettingsSection>
      )}

      {/* A member of an organization signs in through single sign-on only: the
          gateway refuses a password for it, so the page offers none. */}
      {!ssoOnly && (hasPassword || (features.phoneAuth && verifiedPhone) || passwordReauth) && (
        <SettingsSection
          id="settings-password"
          title={
            hasPassword
              ? t('settings.password.change_title', 'Change Password')
              : t('settings.password.set_title', 'Set Password')
          }
          description={
            hasPassword
              ? t(
                  'settings.password.change_description',
                  'Update your password to keep your account secure.',
                )
              : state.user?.email
                ? t(
                    'settings.password.set_description_email',
                    'Set a password so you can also sign in with your email address.',
                  )
                : t(
                    'settings.password.set_description_no_email',
                    'Set a password. To sign in with it, also add an email address above.',
                  )
          }
        >
          <form onSubmit={passwordForm.handleSubmit(onPasswordSubmit)} className="space-y-4">
            {passwordError && (
              <div className="rounded-md border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700">
                {passwordError}
              </div>
            )}
            {passwordSuccess && (
              <div className="rounded-md border border-green-200 bg-green-50 px-4 py-3 text-sm text-green-700">
                {passwordSuccess}
              </div>
            )}

            {hasPassword ? (
              <InputField
                label={t('settings.password.current', 'Current password')}
                type="password"
                autoComplete="current-password"
                error={passwordForm.formState.errors.oldPassword?.message}
                {...passwordForm.register('oldPassword')}
              />
            ) : passwordReauth ? (
              <SsoReauthConfirm reauth={passwordReauth} disabled={passwordLoading} />
            ) : verifiedPhone ? (
              <OwnerPhoneCode
                phone={verifiedPhone}
                purpose="set_password"
                value={setPasswordCode}
                onChange={setSetPasswordCode}
                disabled={passwordLoading}
              />
            ) : null}

            <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
              <InputField
                label={t('settings.password.new', 'New password')}
                type="password"
                hint={t(
                  'auth.reset.new_password_hint',
                  'At least 8 characters with uppercase, lowercase, and numbers',
                )}
                autoComplete="new-password"
                error={passwordForm.formState.errors.newPassword?.message}
                {...passwordForm.register('newPassword')}
              />

              <InputField
                label={t('settings.password.confirm', 'Confirm new password')}
                type="password"
                autoComplete="new-password"
                error={passwordForm.formState.errors.confirmPassword?.message}
                {...passwordForm.register('confirmPassword')}
              />
            </div>

            <div className="flex justify-end">
              <Button type="submit" isLoading={passwordLoading}>
                {hasPassword
                  ? t('settings.password.update_submit', 'Update password')
                  : t('settings.password.set_title', 'Set Password')}
              </Button>
            </div>
          </form>
        </SettingsSection>
      )}

      {showTwoFactor && (
        <div id={TWO_FACTOR_ANCHOR} className="scroll-mt-24">
          <SettingsSection
            title={t('two_factor.settings.title', 'Two-Factor Authentication')}
            description={t(
              'two_factor.settings.description',
              'A code from an authenticator app on your phone, asked for before administrator access. A copied session or password is not enough without it.',
            )}
          >
            <TwoFactorSettings />
          </SettingsSection>
        </div>
      )}

      {/* A member leaves through its organization's removal: the gateway
          refuses the deletion of its account. */}
      {!ssoOnly && (
        <SettingsSection
          title={t('settings.danger.title', 'Danger Zone')}
          description={t(
            'settings.danger.description',
            'Irreversible actions that permanently affect your account.',
          )}
          tone="danger"
        >
          <DangerZone />
        </SettingsSection>
      )}
    </div>
  );
}

export default function SettingsPage() {
  return (
    <ProtectedRoute>
      <SettingsContent />
    </ProtectedRoute>
  );
}
