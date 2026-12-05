'use client';

import { useEffect } from 'react';
import { useRouter } from 'next/navigation';
import { useAuth } from '@/components/providers';
import { ResearchConsentGate } from './ResearchConsentGate';

export function ProtectedRoute({
  children,
  askResearchConsent = true,
}: {
  children: React.ReactNode;
  /**
   * Show the research terms instead of the page to an account that has not
   * consented while the deployment asks for it (`research_consent_required`).
   * Admin passes false: an administrator must always reach the setting that
   * stops the question.
   */
  askResearchConsent?: boolean;
}) {
  const router = useRouter();
  const { state } = useAuth();

  useEffect(() => {
    if (!state.loading && !state.isAuthenticated) {
      router.push('/login');
    }
  }, [state.loading, state.isAuthenticated, router]);

  if (state.loading) {
    return (
      <div role="status" className="flex min-h-screen items-center justify-center">
        <div
          aria-hidden="true"
          className="h-10 w-10 animate-spin rounded-full border-4 border-gray-200 border-t-gray-900"
        />
        <span className="sr-only">Loading…</span>
      </div>
    );
  }

  if (!state.isAuthenticated) {
    return null;
  }

  if (askResearchConsent && state.user?.research_consent_required) {
    return <ResearchConsentGate />;
  }

  return <>{children}</>;
}
