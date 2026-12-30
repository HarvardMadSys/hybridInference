'use client';

import { Suspense, useMemo, useState } from 'react';
import Link from 'next/link';
import { useForm } from 'react-hook-form';
import { zodResolver } from '@hookform/resolvers/zod';
import { z } from 'zod';
import { bindEmail, openAccount } from '@/lib/api/auth';
import { giveResearchConsent } from '@/lib/api/user';
import { createAuthSchemas } from '@/lib/schemas/auth';
import { getErrorMessage } from '@/lib/utils/errors';
import { fill } from '@/lib/utils/interpolate';
import { useHydrated } from '@/lib/hooks/useHydrated';
import { useLinkToken } from '@/lib/hooks/useLinkToken';
import { useAuth } from '@/components/providers/AuthProvider';
import { useConsentCopy } from '@/components/providers/useConsentCopy';
import { useSiteConfig } from '@/components/providers/SiteConfigProvider';
import { useT } from '@/components/providers/useT';
import { AuthField, AuthLoading, AuthNotice } from '@/components/auth/AuthForm';
import { PasswordInput, PasswordRules } from '@/components/auth/PasswordInput';
import { useAuthAppearance } from '@/site-ui/appearance';
import { AuthPageFrame } from '@/site-ui/SiteUiBoundary';
import {
  acceptsDeploymentTerms,
  NO_CONSENT,
  SignupConsentStep,
  type ConsentProgress,
} from '../signup/SignupConsentStep';

export const dynamic = 'force-dynamic';

interface OpenAccountForm {
  email: string;
  password: string;
  confirmPassword: string;
}

/**
 * Where the user of an account an application made for them takes it over: the
 * terms, then an email and a password. The application sends the browser here
 * with a one-time token.
 *
 * Three requests, in an order that can stop anywhere: the password opens the
 * account, the browser signs in to it, and the email is added by a link sent
 * to it. After the first, sending the form again repeats only what failed.
 */
function OpenAccountContent() {
  const t = useT();
  const skin = useAuthAppearance();
  const { features } = useSiteConfig();
  const { login } = useAuth();
  const token = useLinkToken();
  const hydrated = useHydrated();
  const [consent, setConsent] = useState<ConsentProgress>(NO_CONSENT);
  const [consented, setConsented] = useState(false);
  const researchConsent = acceptsDeploymentTerms(
    consent,
    features.researchConsent,
    useConsentCopy(),
  );
  const [loginName, setLoginName] = useState<string | null>(null);
  const [signedIn, setSignedIn] = useState(false);
  const [sentTo, setSentTo] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const schema = useMemo(() => {
    const { emailSchema, passwordSchema } = createAuthSchemas(t);
    return z
      .object({ email: emailSchema, password: passwordSchema, confirmPassword: z.string() })
      .refine((data) => data.password === data.confirmPassword, {
        message: t('auth.validation.passwords_differ', 'Passwords do not match'),
        path: ['confirmPassword'],
      });
  }, [t]);
  const {
    register,
    handleSubmit,
    watch,
    formState: { errors, isSubmitting },
  } = useForm<OpenAccountForm>({ resolver: zodResolver(schema), mode: 'onTouched' });

  const onSubmit = async (data: OpenAccountForm) => {
    if (!token) return;
    setError(null);
    try {
      let name = loginName;
      if (!name) {
        name = await openAccount(token, data.password);
        setLoginName(name);
      }
      if (!signedIn) {
        // Kept when another account was signed in here: the link works only once,
        // so a page drawn afresh would have nothing left to go on with.
        await login(name, data.password, { keepPage: true });
        if (researchConsent) await giveResearchConsent();
        setSignedIn(true);
      }
      await bindEmail({ email: data.email, password: data.password });
      setSentTo(data.email);
    } catch (err) {
      setError(getErrorMessage(err));
    }
  };

  const toDashboard = (
    <Link href="/dashboard" className={skin.submit} data-auth="submit">
      {t('auth.open_account.dashboard', 'Go to the dashboard')}
    </Link>
  );

  if (!token) {
    return (
      <AuthPageFrame
        page="signup"
        kicker={t('auth.reset.invalid_link_kicker', 'LINK EXPIRED')}
        title={t('auth.open_account.invalid_title', 'This link is invalid or has expired')}
        subtitle={t(
          'auth.open_account.invalid_body',
          'Go back to the application and open your account from there again.',
        )}
      >
        {null}
      </AuthPageFrame>
    );
  }

  if (!consented) {
    return (
      <SignupConsentStep
        progress={consent}
        onProgress={setConsent}
        onContinue={() => setConsented(true)}
      />
    );
  }

  if (sentTo) {
    return (
      <AuthPageFrame
        page="signup"
        kicker={t('auth.signup.kicker_result', 'ALMOST THERE')}
        title={t('auth.open_account.done_title', 'Confirm your email')}
        subtitle={fill(
          t(
            'auth.open_account.done_body',
            'We sent a link to {email}. Open it in this browser to sign in with that address from now on.',
          ),
          { email: sentTo },
        )}
      >
        <div className={skin.form} data-auth="form">
          {toDashboard}
        </div>
      </AuthPageFrame>
    );
  }

  return (
    <AuthPageFrame
      page="signup"
      kicker={t('auth.signup.kicker', 'START BUILDING')}
      title={t('auth.open_account.title', 'Open your {app_name} account')}
      subtitle={t('auth.open_account.subtitle', 'Choose how you will sign in to it.')}
    >
      <form method="post" onSubmit={handleSubmit(onSubmit)} className={skin.form} data-auth="form">
        {error && <AuthNotice tone="error">{error}</AuthNotice>}
        {loginName && (
          <AuthNotice>
            {fill(
              t(
                'auth.open_account.login_name',
                'Your password is set. Until an email is confirmed, sign in as {name}.',
              ),
              { name: loginName },
            )}
          </AuthNotice>
        )}

        <AuthField
          id="email"
          label={t('auth.signup.email_label', 'Email')}
          error={errors.email?.message}
        >
          <input
            id="email"
            className={errors.email?.message ? skin.inputError : skin.input}
            data-auth="control"
            type="email"
            autoComplete="email"
            {...register('email')}
          />
        </AuthField>

        {/* Set once: a second try is only about the email. */}
        {!loginName && (
          <>
            <AuthField
              id="password"
              label={t('auth.signup.password_label', 'Password')}
              hint={
                <PasswordRules
                  value={watch('password') ?? ''}
                  hint={t(
                    'auth.signup.password_hint',
                    'At least 8 characters with uppercase, lowercase, and numbers.',
                  )}
                />
              }
              error={errors.password?.message}
            >
              <PasswordInput
                id="password"
                className={errors.password?.message ? skin.inputError : skin.input}
                data-auth="control"
                autoComplete="new-password"
                disabled={!hydrated}
                {...register('password')}
              />
            </AuthField>
            <AuthField
              id="confirmPassword"
              label={t('auth.signup.confirm_password_label', 'Confirm Password')}
              error={errors.confirmPassword?.message}
            >
              <PasswordInput
                id="confirmPassword"
                className={errors.confirmPassword?.message ? skin.inputError : skin.input}
                data-auth="control"
                autoComplete="new-password"
                disabled={!hydrated}
                {...register('confirmPassword')}
              />
            </AuthField>
          </>
        )}

        <button
          type="submit"
          className={skin.submit}
          data-auth="submit"
          disabled={isSubmitting || !hydrated}
          aria-busy={isSubmitting}
        >
          {t('auth.open_account.submit', 'Open account')}
        </button>
        {signedIn && toDashboard}
        <p className="text-center text-xs text-gray-500">
          {t(
            'auth.open_account.application_key',
            'The application keeps an API key on this account until you revoke it.',
          )}
        </p>
      </form>
    </AuthPageFrame>
  );
}

export default function OpenAccountPage() {
  return (
    <Suspense fallback={<AuthLoading />}>
      <OpenAccountContent />
    </Suspense>
  );
}
