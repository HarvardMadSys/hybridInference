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
      <div className="flex items-center justify-center min-h-screen">
        <div className="h-12 w-12 animate-spin rounded-full border-4 border-gray-300 border-t-blue-600"></div>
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
