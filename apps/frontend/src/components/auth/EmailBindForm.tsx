'use client';

import { useEffect, useMemo, useRef, useState } from 'react';
import { useForm } from 'react-hook-form';
import { zodResolver } from '@hookform/resolvers/zod';
import { bindEmail, resendVerification } from '@/lib/api/auth';
import { createAuthSchemas, type EmailBindFormData } from '@/lib/schemas/auth';
import { APIError, getErrorMessage } from '@/lib/utils/errors';
import { fill } from '@/lib/utils/interpolate';
import { useT } from '@/components/providers/useT';
import { NEUTRAL_AUTH_APPEARANCE, useAuthAppearance } from '@/site-ui/appearance';
import { InputField } from '@/components/ui/InputField';
import { isCompleteCode, OwnerPhoneCode } from '@/components/features/auth/OwnerPhoneCode';
import {
  SsoReauthConfirm,
  ssoReauthRequired,
  useSsoReauth,
} from '@/components/features/auth/SsoReauth';
import { AuthField, AuthNotice } from './AuthForm';

/**
 * Bind an email to the signed-in account, or change it.
 *
 * The owner confirms the way the account signs in: its current password, or,
 * for an account without one, a code sent to its verified `phone`, or, with
 * neither, a sign-in at its identity provider. The address itself is then
 * proven by a link sent to it.
 *
 * The current address is marked verified only when `currentEmailVerified`
 * says its owner proved it. An account that signed up while the deployment
 * did not ask for that has an address nobody proved: the form says so, and
 * sends it a verification link on request.
 */
export function EmailBindForm({
  currentEmail,
  currentEmailVerified = false,
  hasPassword,
  phone,
  onSuccess,
}: {
  currentEmail?: string | null;
  currentEmailVerified?: boolean;
  hasPassword: boolean;
  phone?: string | null;
  onSuccess: () => Promise<void>;
}) {
  const t = useT();
  const skin = useAuthAppearance();
  const schemas = useMemo(() => createAuthSchemas(t), [t]);
  // Set for an account that confirms through its identity provider.
  const reauth = useSsoReauth('bind_email');
  const {
    register,
    handleSubmit,
    reset,
    watch,
    getValues,
    formState: { errors },
  } = useForm<EmailBindFormData>({
    resolver: zodResolver(schemas.emailBindSchema),
    // Back from the provider, the address typed before leaving is still here.
    defaultValues: { email: reauth?.draft ?? currentEmail ?? '' },
  });
  const [password, setPassword] = useState('');
  const [phoneCode, setPhoneCode] = useState('');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [sendingLink, setSendingLink] = useState(false);

  // Follow the account's address when it changes, not when the form mounts:
  // what the field starts with is decided above.
  const shownFor = useRef(currentEmail);
  useEffect(() => {
    if (shownFor.current === currentEmail) return;
    shownFor.current = currentEmail;
    reset({ email: currentEmail || '' });
  }, [currentEmail, reset]);

  const watchedEmail = watch('email');
  const isUnchangedCurrent =
    Boolean(currentEmail) &&
    (watchedEmail || '').trim().toLowerCase() === currentEmail?.trim().toLowerCase();

  const onSubmit = async (data: EmailBindFormData) => {
    if (loading) return;
    const trimmed = data.email.trim();
    if (currentEmail && trimmed.toLowerCase() === currentEmail.trim().toLowerCase()) {
      setError(
        t(
          'auth.email_bind.same_email',
          'Please enter a different email address to change your email.',
        ),
      );
      return;
    }
    if (reauth) {
      if (!reauth.confirmed) {
        setError(ssoReauthRequired(t, reauth.provider));
        return;
      }
    } else if (hasPassword ? !password : !isCompleteCode(phoneCode)) {
      setError(
        hasPassword
          ? t(
              'auth.email_bind.password_required',
              'Enter your current password to confirm this change.',
            )
          : t('settings.password.code_required', 'Enter the verification code sent to your phone.'),
      );
      return;
    }
    setLoading(true);
    setError(null);
    setNotice(null);
    try {
      const result = await bindEmail(
        // Confirmed at the identity provider: the request carries no proof of its own.
        reauth
          ? { email: trimmed }
          : hasPassword
            ? { email: trimmed, password }
            : { email: trimmed, phone_code: phoneCode },
      );
      reauth?.settle();
      setPassword('');
      setPhoneCode('');
      await onSuccess();
      setNotice(
        result.email_verified
          ? t('auth.email_bind.updated', 'Email address updated successfully.')
          : fill(
              // Opening the link adds nothing: this account confirms it, signed in.
              t(
                'auth.email_bind.sent',
                'We sent a link to {email}. Open it in a browser where you are signed in to this account, and confirm there to add the address.',
              ),
              { email: result.email },
            ),
      );
    } catch (err) {
      reauth?.settle(err);
      const suspensionMessage =
        err instanceof APIError && err.code === 'ACCOUNT_SUSPENDED'
          ? (err.details?.suspension_message as string | undefined)
          : undefined;
      setError(suspensionMessage || getErrorMessage(err));
    } finally {
      setLoading(false);
    }
  };

  // The answer is the same whether or not a link went out (the gateway does
  // not say which addresses need one), so it is reported as sent.
  const sendVerificationLink = async () => {
    if (!currentEmail || sendingLink) return;
    setSendingLink(true);
    setError(null);
    setNotice(null);
    try {
      await resendVerification(currentEmail);
      setNotice(
        fill(
          t(
            'auth.email_bind.verification_sent',
            'We sent a verification link to {email}. Follow it to verify the address.',
          ),
          { email: currentEmail },
        ),
      );
    } catch (err) {
      setError(getErrorMessage(err));
    } finally {
      setSendingLink(false);
    }
  };

  const unverifiedCurrent = Boolean(currentEmail) && !currentEmailVerified;
  const isNeutral = skin === NEUTRAL_AUTH_APPEARANCE;
  const hintText = currentEmail
    ? t(
        'auth.email_bind.change_hint',
        'Enter a new email address to send a verification link. Your current email stays active until verified.',
      )
    : t('auth.email_bind.bind_hint', 'We will send a verification link to this address.');
  const submitLabel = loading
    ? t('auth.email_bind.sending', 'Sending…')
    : currentEmail
      ? t('auth.email_bind.change', 'Change Email')
      : t('auth.email_bind.send', 'Send verification email');

  const submitButton = (
    <button
      type="submit"
      className={isNeutral ? skin.submit.replace(/\bw-full\b/, '') : skin.submit}
      data-auth="submit"
      disabled={loading || isUnchangedCurrent}
      aria-busy={loading}
    >
      {submitLabel}
    </button>
  );

  return (
    <form
      onSubmit={handleSubmit(onSubmit)}
      className={isNeutral ? 'space-y-4' : skin.form}
      data-auth="form"
    >
      {error && <AuthNotice tone="error">{error}</AuthNotice>}
      {notice && <AuthNotice tone="ok">{notice}</AuthNotice>}
      <AuthField
        id="bind-email"
        label={t('auth.signup.email_label', 'Email')}
        hint={hintText}
        error={errors.email?.message}
      >
        <div className="relative mt-1.5">
          <input
            id="bind-email"
            className={`${errors.email ? skin.inputError : skin.input} !mt-0 ${isUnchangedCurrent ? 'pr-24' : ''}`}
            data-auth="control"
            type="email"
            autoComplete="email"
            placeholder="name@example.com"
            disabled={loading}
            {...register('email', {
              onChange: () => {
                setError(null);
              },
            })}
          />
          {isUnchangedCurrent && unverifiedCurrent && (
            <span className="pointer-events-none absolute right-3 top-1/2 inline-flex -translate-y-1/2 items-center rounded-full bg-amber-50 px-2.5 py-0.5 text-xs font-medium text-amber-800 ring-1 ring-inset ring-amber-600/20">
              {t('auth.email_bind.not_verified', 'Not verified')}
            </span>
          )}
          {isUnchangedCurrent && !unverifiedCurrent && (
            <span className="pointer-events-none absolute right-3 top-1/2 inline-flex -translate-y-1/2 items-center gap-1 rounded-full bg-emerald-50 px-2.5 py-0.5 text-xs font-medium text-emerald-700 ring-1 ring-inset ring-emerald-600/20">
              <svg
                className="h-3 w-3 text-emerald-600"
                viewBox="0 0 20 20"
                fill="currentColor"
                aria-hidden="true"
              >
                <path
                  fillRule="evenodd"
                  d="M16.704 4.153a.75.75 0 01.143 1.052l-8 10.5a.75.75 0 01-1.127.075l-4.5-4.5a.75.75 0 011.06-1.06l3.894 3.893 7.48-9.817a.75.75 0 011.05-.143z"
                  clipRule="evenodd"
                />
              </svg>
              {t('settings.phone.verified', 'Verified')}
            </span>
          )}
        </div>
      </AuthField>
      {unverifiedCurrent && (
        <AuthNotice>
          <p>{t('auth.email_bind.unverified_hint', 'This address is not verified yet.')}</p>
          <button
            type="button"
            onClick={sendVerificationLink}
            className={skin.linkButton}
            disabled={sendingLink || loading}
            aria-busy={sendingLink}
          >
            {t('auth.email_bind.send_verification', 'Send a verification link')}
          </button>
        </AuthNotice>
      )}
      {reauth ? (
        <SsoReauthConfirm reauth={reauth} draft={() => getValues('email')} disabled={loading} />
      ) : hasPassword ? (
        <InputField
          label={t('auth.email_bind.current_password', 'Current password')}
          type="password"
          autoComplete="current-password"
          hint={t('auth.email_bind.current_password_hint', 'Confirms that this change is yours.')}
          value={password}
          onChange={(event) => {
            setPassword(event.target.value);
            setError(null);
          }}
          disabled={loading}
        />
      ) : phone ? (
        <OwnerPhoneCode
          phone={phone}
          purpose="bind_email"
          value={phoneCode}
          onChange={(code) => {
            setPhoneCode(code);
            setError(null);
          }}
          disabled={loading}
        />
      ) : null}
      {isNeutral ? <div className="flex justify-end">{submitButton}</div> : submitButton}
    </form>
  );
}
