'use client';

import { Suspense, useCallback, useEffect, useState } from 'react';
import Link from 'next/link';
import toast from 'react-hot-toast';
import {
  confirmEmailBind,
  describeVerificationLink,
  resendVerification,
  verifyEmail,
  type EmailBindAccount,
  type EmailBindLink,
} from '@/lib/api/auth';
import { useLinkToken } from '@/lib/hooks/useLinkToken';
import { loginHref, recallAuthNext, signupHref } from '@/lib/utils/authNext';
import { getErrorMessage, APIError } from '@/lib/utils/errors';
import { userAccountLabel } from '@/lib/utils/userLabel';
import type { Translate } from '@/lib/i18n/translate';
import { useAuth } from '@/components/providers';
import type { AuthUser } from '@/components/providers/AuthProvider';
import { useT } from '@/components/providers/useT';
import { AuthField, AuthLoading, AuthNotice } from '@/components/auth/AuthForm';
import { useAuthAppearance } from '@/site-ui/appearance';
import { AuthPageFrame } from '@/site-ui/SiteUiBoundary';
import { fill } from '@/lib/utils/interpolate';

export const dynamic = 'force-dynamic';

/** Where an account's sign-in email is shown. */
const SETTINGS_PAGE = '/dashboard/settings';

/** The account a link to add an address names, as the mail that carried it did. */
function requestingAccount(t: Translate, link: EmailBindLink): string {
  const account = link.account;
  if (!account) return t('auth.verify.bind_account_unnamed', 'an existing account');
  const phrases: Record<typeof account.kind, string> = {
    email: t('auth.verify.bind_account_email', 'the account that signs in with {value}'),
    login_name: t(
      'auth.verify.bind_account_login_name',
      'the account that signs in with the username {value}',
    ),
    phone: t(
      'auth.verify.bind_account_phone',
      'the account that signs in with the mobile number ending in {value}',
    ),
  };
  return fill(phrases[account.kind], { value: account.value });
}

/**
 * Whether the signed-in account is plainly not the one that asked: it signs in
 * with another email or login name than the link names. Only a hint for the
 * page; the gateway refuses any other account whatever this says.
 */
function isAnotherAccount(user: AuthUser | null, account: EmailBindAccount): boolean {
  const differs = (mine: string | null | undefined): boolean => {
    const value = mine?.trim().toLowerCase();
    return Boolean(value) && value !== account.value.trim().toLowerCase();
  };
  if (account.kind === 'email') return differs(user?.email);
  if (account.kind === 'login_name') return differs(user?.login_name);
  return false;
}

function VerifyEmailContent(): JSX.Element {
  const t = useT();
  const skin = useAuthAppearance();
  const { state: auth, refreshUser } = useAuth();
  // Taken out of the address once read: see useLinkToken.
  const token = useLinkToken();
  const [status, setStatus] = useState<
    'loading' | 'ask' | 'success' | 'error' | 'already_verified' | 'bind' | 'bound'
  >('loading');
  const [message, setMessage] = useState('');
  // A sign-up link names the address it verifies. Opening it verifies
  // nothing: whoever signs up types the address, and a mail scanner opens the
  // link too, so the address is verified only when its reader presses the
  // button.
  const [address, setAddress] = useState('');
  const [isVerifying, setIsVerifying] = useState(false);
  // A link that adds an address to an existing account. Opening it adds
  // nothing: the account that asked confirms it here, signed in, with a press
  // of the button, so neither a mail scanner nor the address's owner adds the
  // address to someone else's account by following it.
  const [bind, setBind] = useState<EmailBindLink | null>(null);
  const [isConfirming, setIsConfirming] = useState(false);
  const [bindError, setBindError] = useState('');
  // A bad/expired verification link carries no email, so collect one here to
  // request a fresh verification email instead of dead-ending the user.
  const [resendEmail, setResendEmail] = useState('');
  const [isResending, setIsResending] = useState(false);
  const [resendDone, setResendDone] = useState(false);
  // Where the visitor was going when they signed up, if this browser kept it
  // (see authNext): logging in after verifying goes on there. Read after
  // mount, since the server has no storage to render it from.
  const [next, setNext] = useState<string | null>(null);
  useEffect(() => {
    setNext(recallAuthNext());
  }, []);

  const handleResend = async (e: React.FormEvent): Promise<void> => {
    e.preventDefault();
    if (!resendEmail.trim()) return;
    setIsResending(true);
    try {
      await resendVerification(resendEmail.trim());
      setResendDone(true);
      toast.success(
        t('auth.verify.resent_toast', 'Verification email sent. Please check your inbox.'),
      );
    } catch (err) {
      toast.error(getErrorMessage(err));
    } finally {
      setIsResending(false);
    }
  };

  // A link that cannot be used, or was: what the gateway's refusal says.
  const showRefusal = useCallback(
    (err: unknown): void => {
      // Check if token was already used (user already verified)
      if (err instanceof APIError && err.code === 'TOKEN_ALREADY_USED') {
        setStatus('already_verified');
        setMessage(
          t(
            'auth.verify.already_message',
            'Your email has already been verified. You can login now.',
          ),
        );
      } else {
        setStatus('error');
        // Name the link, not an internal "token"; the gateway's code says
        // the credential itself was refused.
        const unusableLink =
          err instanceof APIError && ['INVALID_TOKEN', 'TOKEN_EXPIRED'].includes(err.code);
        setMessage(
          unusableLink
            ? t('auth.verify.invalid_link', 'This verification link is invalid or has expired.')
            : getErrorMessage(err),
        );
      }
    },
    [t],
  );

  useEffect(() => {
    if (!token) {
      setStatus('error');
      setMessage(
        t('auth.verify.invalid_link', 'This verification link is invalid or has expired.'),
      );
      return;
    }

    // Only described here, which changes nothing.
    describeVerificationLink(token)
      .then((response) => {
        if (response.bind) {
          setBind(response.bind);
          setStatus('bind');
          return;
        }
        if (response.email_verified) {
          setStatus('already_verified');
          setMessage(
            t(
              'auth.verify.already_message',
              'Your email has already been verified. You can login now.',
            ),
          );
          return;
        }
        setAddress(response.email ?? '');
        setStatus('ask');
      })
      .catch(showRefusal);
  }, [token, t, showRefusal]);

  const handleVerify = async (): Promise<void> => {
    if (!token) return;
    setIsVerifying(true);
    try {
      const response = await verifyEmail(token);
      setStatus('success');
      setMessage(
        response.message || t('auth.verify.success_fallback', 'Email verified successfully!'),
      );
    } catch (err) {
      showRefusal(err);
    } finally {
      setIsVerifying(false);
    }
  };

  const handleConfirmBind = async (): Promise<void> => {
    if (!token) return;
    setIsConfirming(true);
    setBindError('');
    try {
      const response = await confirmEmailBind(token);
      setStatus('bound');
      setMessage(response.message || t('auth.verify.bound_fallback', 'Email address added.'));
      void refreshUser();
    } catch (err) {
      // Another account signed in, an address refused or a link gone stale:
      // the gateway's sentence says which.
      setBindError(getErrorMessage(err));
    } finally {
      setIsConfirming(false);
    }
  };

  const titles: Record<typeof status, string> = {
    loading: t('auth.verify.loading_title', 'Verifying Email'),
    ask: t('auth.verify.ask_title', 'Verify This Address?'),
    success: t('auth.verify.success_title', 'Email Verified'),
    already_verified: t('auth.verify.already_title', 'Already Verified'),
    error: t('auth.verify.error_title', 'Verification Failed'),
    bind: t('auth.verify.bind_title', 'Add This Address?'),
    bound: t('auth.verify.bound_title', 'Address Added'),
  };
  const bodies: Record<typeof status, string> = {
    loading: t('auth.verify.loading_body', 'Please wait while we verify your email address.'),
    ask: t(
      'auth.verify.ask_body',
      'Opening this link verified nothing. The address is verified only if you ask.',
    ),
    success: t(
      'auth.verify.success_body',
      'Your account is now active. You can log in to continue.',
    ),
    already_verified: t(
      'auth.verify.already_body',
      'Your email is already verified. You can log in to continue.',
    ),
    error: t('auth.verify.error_body', 'We were unable to verify your email.'),
    bind: t(
      'auth.verify.bind_body',
      'Opening this link added nothing. Only the account that asked can add the address.',
    ),
    bound: t('auth.verify.bound_body', 'Your account now signs in with this address.'),
  };
  const verified = status === 'success' || status === 'already_verified';

  return (
    <AuthPageFrame
      page="verify-email"
      kicker={t('auth.verify.kicker', 'EMAIL VERIFICATION')}
      title={titles[status]}
      subtitle={bodies[status]}
      legal={
        <>
          {t('auth.legal.see', 'See')}{' '}
          <Link href="/terms">{t('chrome.footer.terms', 'Terms')}</Link>
        </>
      }
    >
      <div className={skin.form} data-auth="form">
        {status === 'loading' && <AuthLoading />}

        {status === 'error' && message ? <AuthNotice tone="error">{message}</AuthNotice> : null}

        {verified && message ? <AuthNotice tone="ok">{message}</AuthNotice> : null}

        {status === 'ask' && (
          <>
            <AuthNotice>
              <p>
                {fill(
                  t(
                    'auth.verify.ask_request',
                    'Someone signed up for an account with {email}. If that was you, verify the address to finish signing up.',
                  ),
                  { email: address || t('auth.verify.ask_this_address', 'this address') },
                )}
              </p>
              <p>
                {t(
                  'auth.verify.ask_not_you',
                  'If it was not you, close this page: the address stays unverified.',
                )}
              </p>
            </AuthNotice>
            <button
              type="button"
              onClick={handleVerify}
              className={skin.submit}
              data-auth="submit"
              disabled={isVerifying}
              aria-busy={isVerifying}
            >
              {t('auth.verify.ask_confirm', 'Verify this address')}
            </button>
          </>
        )}

        {verified && (
          <Link href={loginHref(next)} className={skin.submit} data-auth="submit" prefetch={false}>
            {t('auth.verify.go_to_login', 'Go to Login')}
          </Link>
        )}

        {status === 'bind' && bind && (
          <>
            <AuthNotice>
              <p>
                {fill(
                  t(
                    'auth.verify.bind_request',
                    'This link adds {email} to {account}. That account then signs in with the address, and its password resets are sent there.',
                  ),
                  { email: bind.email, account: requestingAccount(t, bind) },
                )}
              </p>
              <p>
                {t(
                  'auth.verify.bind_only_yours',
                  'Add it only if that is your own account and you asked for this. If not, close this page: nothing changes.',
                )}
              </p>
            </AuthNotice>

            {bindError ? <AuthNotice tone="error">{bindError}</AuthNotice> : null}

            {auth.loading ? (
              <AuthLoading />
            ) : auth.isAuthenticated &&
              bind.account &&
              isAnotherAccount(auth.user, bind.account) ? (
              <p className="text-sm">
                {fill(
                  t(
                    'auth.verify.bind_other_account',
                    'You are signed in as {account}, which is not the account that asked. If that one is yours, sign in to it in this browser, then open the link in the email again.',
                  ),
                  { account: userAccountLabel(auth.user) },
                )}
              </p>
            ) : auth.isAuthenticated ? (
              <>
                <p className="text-sm">
                  {fill(t('auth.verify.bind_signed_in', 'You are signed in as {account}.'), {
                    account: userAccountLabel(auth.user),
                  })}
                </p>
                <button
                  type="button"
                  onClick={handleConfirmBind}
                  className={skin.submit}
                  data-auth="submit"
                  disabled={isConfirming}
                  aria-busy={isConfirming}
                >
                  {t('auth.verify.bind_confirm', 'Add the address to this account')}
                </button>
              </>
            ) : (
              <>
                <p className="text-sm">
                  {t(
                    'auth.verify.bind_sign_in',
                    'If it is your account, sign in to it in this browser, then open the link in the email again.',
                  )}
                </p>
                <Link
                  href={loginHref(null)}
                  className={skin.submit}
                  data-auth="submit"
                  prefetch={false}
                >
                  {t('auth.verify.go_to_login', 'Go to Login')}
                </Link>
              </>
            )}
          </>
        )}

        {status === 'bound' && (
          <>
            {message ? <AuthNotice tone="ok">{message}</AuthNotice> : null}
            <Link href={SETTINGS_PAGE} className={skin.submit} data-auth="submit" prefetch={false}>
              {t('auth.verify.go_to_settings', 'Go to Account Settings')}
            </Link>
          </>
        )}

        {status === 'error' &&
          (resendDone ? (
            <AuthNotice tone="ok">
              <p>
                {fill(
                  t(
                    'auth.verify.resent_notice',
                    'A new verification email is on its way to {email}. Please check your inbox (and spam folder), then follow the link to finish verifying.',
                  ),
                  { email: resendEmail.trim() },
                )}
              </p>
              <button
                type="button"
                onClick={() => setResendDone(false)}
                className={skin.linkButton}
              >
                {t('auth.verify.try_another', 'Entered the wrong email? Try another one')}
              </button>
            </AuthNotice>
          ) : (
            <form method="post" onSubmit={handleResend} className={skin.form} data-auth="form">
              <p className="text-sm">
                {t(
                  'auth.verify.resend_prompt',
                  "Need a new link? Enter your email and we'll send a fresh verification email.",
                )}
              </p>
              <AuthField id="resend-email" label={t('auth.verify.email_label', 'Email')}>
                <input
                  id="resend-email"
                  className={skin.input}
                  data-auth="control"
                  type="email"
                  autoComplete="email"
                  value={resendEmail}
                  onChange={(e) => setResendEmail(e.target.value)}
                  required
                />
              </AuthField>
              <button
                type="submit"
                className={skin.submit}
                data-auth="submit"
                disabled={isResending}
                aria-busy={isResending}
              >
                {t('auth.verify.resend_button', 'Resend verification email')}
              </button>
            </form>
          ))}

        {status === 'error' && (
          <div className="flex items-center justify-center gap-4" data-auth="secondary-actions">
            <Link href={signupHref(next)} className={skin.linkButton} prefetch={false}>
              {t('auth.verify.signup_again', 'Sign Up Again')}
            </Link>
            <Link href={loginHref(next)} className={skin.linkButton} prefetch={false}>
              {t('auth.verify.back_to_login', 'Back to Login')}
            </Link>
          </div>
        )}
      </div>
    </AuthPageFrame>
  );
}

export default function VerifyEmailPage(): JSX.Element {
  return (
    <Suspense fallback={<AuthLoading />}>
      <VerifyEmailContent />
    </Suspense>
  );
}
