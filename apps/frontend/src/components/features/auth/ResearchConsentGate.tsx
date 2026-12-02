'use client';

import { useState } from 'react';
import Link from 'next/link';
import { ConsentChecklist, NO_CONSENT, type ConsentProgress } from '@/app/signup/SignupConsentStep';
import { useAuth } from '@/components/providers';
import { useBranding } from '@/components/providers/SiteConfigProvider';
import { useT } from '@/components/providers/useT';
import { Button } from '@/components/ui/Button';
import { giveResearchConsent } from '@/lib/api/user';
import { APIError, getErrorMessage } from '@/lib/utils/errors';
import { fill } from '@/lib/utils/interpolate';

/**
 * Shown in place of a console page to a signed-in account that has not
 * consented to research use while the deployment asks for it
 * (`research_consent_required`): an account that signed up before the
 * deployment asked, or that single sign-on or first-run setup created.
 *
 * It asks what sign-up asks a new account: the research terms and every
 * confirmation, through the same checklist. Agreeing records the consent and
 * the page appears; declining signs the account out of this browser. Admin is
 * not behind it (`ProtectedRoute`'s `askResearchConsent`), so an administrator
 * can always reach the setting; the gate says so to one.
 */
export function ResearchConsentGate(): JSX.Element {
  const t = useT();
  const branding = useBranding();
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
            'auth.research_gate.reload_failed',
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
        aria-labelledby="research-gate-title"
        className="rounded-xl border border-gray-200 bg-white p-6 shadow-sm sm:p-8"
      >
        <p className="text-xs font-semibold tracking-wide text-gray-500">
          {t('auth.research_gate.kicker', 'BEFORE YOU CONTINUE')}
        </p>
        <h1 id="research-gate-title" className="mt-1 text-xl font-semibold text-gray-900">
          {t('auth.research_gate.title', 'Consent to research use')}
        </h1>
        <p className="mt-2 text-sm text-gray-600">
          {fill(
            t(
              'auth.research_gate.intro',
              '{app_name} now asks everyone who uses it to agree to its research terms. Please read them and confirm each item to continue. If you decline, you will be signed out.',
            ),
            { app_name: branding.appName },
          )}
        </p>
        {state.user?.is_admin ? (
          <p className="mt-2 text-sm text-gray-600">
            {t(
              'auth.research_gate.admin',
              'As an administrator, you can open Admin without agreeing.',
            )}{' '}
            <Link
              href="/dashboard/admin"
              className="font-medium text-blue-600 hover:text-blue-700"
              prefetch={false}
            >
              {t('auth.research_gate.admin_link', 'Open Admin')}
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
            research
            bleed
            actions={(complete) => (
              <div className="flex flex-col gap-2 sm:flex-row-reverse">
                <Button
                  className="sm:flex-1"
                  disabled={!complete || pending !== null}
                  isLoading={pending === 'agree'}
                  onClick={agree}
                >
                  {t('auth.research_gate.agree', 'Agree and continue')}
                </Button>
                <Button
                  className="sm:flex-1"
                  variant="secondary"
                  disabled={pending !== null}
                  isLoading={pending === 'decline'}
                  onClick={decline}
                >
                  {t('auth.research_gate.decline', 'Decline and sign out')}
                </Button>
              </div>
            )}
          />
        </div>
      </section>
    </div>
  );
}
