'use client';

import { useState } from 'react';
import Link from 'next/link';
import { ConsentChecklist, NO_CONSENT, type ConsentProgress } from '@/app/signup/SignupConsentStep';
import { useAuth } from '@/components/providers';
import { useConsentCopy } from '@/components/providers/useConsentCopy';
import { useT } from '@/components/providers/useT';
import { Button } from '@/components/ui/Button';
import { giveResearchConsent } from '@/lib/api/user';
import { APIError, getErrorMessage } from '@/lib/utils/errors';

/**
 * The deployment decides who is asked, what is shown and which confirmations
 * to collect. Only the console can refresh an account or end its session.
 * Administrators retain access to the settings that control collection.
 */
export function AccountConsentGate(): JSX.Element {
  const t = useT();
  const screen = useConsentCopy()?.sign_in;
  const { state, refreshUser, logout } = useAuth();
  const [progress, setProgress] = useState<ConsentProgress>(NO_CONSENT);
  const [pending, setPending] = useState<'agree' | 'decline' | null>(null);
  const [error, setError] = useState<string | null>(null);

  const agree = async () => {
    setPending('agree');
    setError(null);
    try {
      await giveResearchConsent();
      // The gate goes once the profile says so; a profile that could not be
      // read leaves it up, and agreeing again changes nothing on the gateway.
      if (!(await refreshUser())) {
        setError(
          t(
            'auth.consent.reload_failed',
            'Your consent was recorded, but your account could not be reloaded. Try again.',
          ),
        );
      }
    } catch (err) {
      // 409: the deployment stopped asking while the question was open. The
      // profile says so by now, and reading it again takes the question down;
      // should it still ask, the refusal stays in view.
      if (err instanceof APIError && err.statusCode === 409) await refreshUser();
      setError(getErrorMessage(err));
    } finally {
      setPending(null);
    }
  };

  const decline = async () => {
    setPending('decline');
    setError(null);
    try {
      // Signed out, the page's own guard takes the browser to sign-in.
      await logout();
    } catch (err) {
      setError(getErrorMessage(err));
      setPending(null);
    }
  };

  return (
    <div className="mx-auto w-full max-w-3xl py-6 sm:py-10">
      <section
        aria-labelledby="account-consent-title"
        className="rounded-xl border border-gray-200 bg-white p-6 shadow-sm sm:p-8"
      >
        <p className="text-xs font-semibold tracking-wide text-gray-500">{screen?.kicker}</p>
        <h1 id="account-consent-title" className="mt-1 text-xl font-semibold text-gray-900">
          {screen?.title ?? t('auth.consent.terms_title', 'Terms of Service')}
        </h1>
        <p className="mt-2 text-sm text-gray-600">{screen?.intro}</p>
        {state.user?.is_admin ? (
          <p className="mt-2 text-sm text-gray-600">
            {t('auth.consent.admin', 'As an administrator, you can open Admin without agreeing.')}{' '}
            <Link
              href="/dashboard/admin"
              className="font-medium text-blue-600 hover:text-blue-700"
              prefetch={false}
            >
              {t('auth.consent.admin_link', 'Open Admin')}
            </Link>
          </p>
        ) : null}
        {error ? (
          <p role="alert" className="mt-4 rounded-md bg-red-50 px-3 py-2 text-sm text-red-700">
            {error}
          </p>
        ) : null}
        <div className="mt-6 space-y-4">
          <ConsentChecklist
            progress={progress}
            onProgress={setProgress}
            surface="sign_in"
            bleed
            actions={(complete) => (
              <div className="flex flex-col gap-2 sm:flex-row-reverse">
                <Button
                  className="sm:flex-1"
                  disabled={!complete || pending !== null}
                  isLoading={pending === 'agree'}
                  onClick={agree}
                >
                  {screen?.submit ?? t('auth.consent.agree', 'Agree and continue')}
                </Button>
                <Button
                  className="sm:flex-1"
                  variant="secondary"
                  disabled={pending !== null}
                  isLoading={pending === 'decline'}
                  onClick={decline}
                >
                  {screen?.decline ?? t('auth.consent.decline', 'Decline and sign out')}
                </Button>
              </div>
            )}
          />
        </div>
      </section>
    </div>
  );
}
