'use client';

import { useEffect } from 'react';
import Link from 'next/link';
import { useRouter } from 'next/navigation';
import { ProtectedRoute } from '@/components/features/auth/ProtectedRoute';
import { useAuth } from '@/components/providers';
import { LocaleProvider } from '@/components/providers/LocaleProvider';

export default function AdminLayout({ children }: { children: React.ReactNode }) {
  const { state } = useAuth();
  const router = useRouter();

  useEffect(() => {
    if (!state.loading && state.isAuthenticated && !state.user?.is_admin) {
      router.replace('/dashboard');
    }
  }, [state.loading, state.isAuthenticated, state.user, router]);

  return (
    // HTML lang alone does not change React's translation context. Keep every
    // admin descendant (including portals) English without changing the user's
    // saved language or the surrounding console.
    <LocaleProvider locale="en" catalog={undefined} moduleLocale="">
      {/* Not behind the research consent question: an administrator who has
          not agreed must still reach the setting that asks it. */}
      <ProtectedRoute askResearchConsent={false}>
        {!state.user?.is_admin ? (
          <div
            lang="en"
            className="flex min-h-[50vh] flex-col items-center justify-center text-center"
          >
            <h1 className="text-lg font-semibold text-gray-900">Admin access required</h1>
            <p className="mt-1 text-sm text-gray-500">
              You don&apos;t have permission to view this page.
            </p>
            <Link
              href="/dashboard"
              className="mt-5 text-sm font-medium text-gray-900 underline decoration-gray-300 underline-offset-4 hover:decoration-gray-900 transition"
            >
              Back to Dashboard
            </Link>
          </div>
        ) : (
          // Administration is not translated: it is for the operators, not the
          // console's users, and stays in English whatever language the reader
          // chose. `lang` says so to screen readers and browser translation.
          <div lang="en" className="w-full pb-20">
            {/* Each part draws its own frame (`AdminFrame`): the tabs have the
              Admin header and the row of tabs, and the pages of one
              organization have that organization's header and tabs. */}
            {children}
          </div>
        )}
      </ProtectedRoute>
    </LocaleProvider>
  );
}
