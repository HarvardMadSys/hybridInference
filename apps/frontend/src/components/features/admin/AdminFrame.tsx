'use client';

import type { ReactNode } from 'react';
import Link from 'next/link';
import { useAuth } from '@/components/providers';
import { AdminSsoReturn } from '@/components/features/admin/AdminSsoReturn';
import { AdminTwoFactorGate } from '@/components/features/twoFactor/AdminTwoFactorGate';

/**
 * The frame of an Admin page: one short line of chrome (where you are and the
 * way back), then the second factor that administration needs, then a row of
 * tabs and the page. The tabs of the Admin console and the pages of one
 * organization each draw it with their own header and tabs.
 */
export function AdminFrame({
  header,
  nav,
  children,
}: {
  header: ReactNode;
  nav: ReactNode;
  children: ReactNode;
}) {
  const { state } = useAuth();
  return (
    <>
      {header}
      <AdminTwoFactorGate>
        {/* A guarded change confirmed at the identity provider comes back here. */}
        <AdminSsoReturn userId={state.user?.id ?? ''}>
          {nav}
          <main>{children}</main>
        </AdminSsoReturn>
      </AdminTwoFactorGate>
    </>
  );
}

/** The way back in the header line: an arrow and the place it leads to. */
export function AdminBackLink({ href, children }: { href: string; children: ReactNode }) {
  return (
    <Link
      href={href}
      className="group flex shrink-0 items-center gap-1 rounded text-[13px] text-gray-500 transition hover:text-gray-900"
    >
      <svg
        className="h-3.5 w-3.5 transition group-hover:-translate-x-px"
        fill="none"
        viewBox="0 0 24 24"
        stroke="currentColor"
        strokeWidth={2.5}
        aria-hidden="true"
      >
        <path
          strokeLinecap="round"
          strokeLinejoin="round"
          d="M10.5 19.5L3 12m0 0l7.5-7.5M3 12h18"
        />
      </svg>
      {children}
    </Link>
  );
}
