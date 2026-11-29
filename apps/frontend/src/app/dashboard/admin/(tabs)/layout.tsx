'use client';

import { AdminBackLink, AdminFrame } from '@/components/features/admin/AdminFrame';
import { AdminTabNav } from '@/components/features/admin/AdminTabNav';

/** The tabs of the Admin console, below the Admin header. */
export default function AdminTabsLayout({ children }: { children: React.ReactNode }) {
  return (
    <AdminFrame
      header={
        // One short line of chrome: where you are and the way back, so the
        // tab's own content starts near the top of the window.
        <header className="flex items-center gap-2">
          <AdminBackLink href="/dashboard">Dashboard</AdminBackLink>
          <span aria-hidden="true" className="text-[13px] text-gray-300">
            /
          </span>
          <h1 className="text-[18px] font-semibold tracking-tight text-gray-900">Admin</h1>
        </header>
      }
      nav={<AdminTabNav />}
    >
      {children}
    </AdminFrame>
  );
}
