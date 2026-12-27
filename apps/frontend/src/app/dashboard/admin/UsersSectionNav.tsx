'use client';

import { useReports } from '@/report-ui/useReports';
import { AdminSectionNav } from './AdminSectionNav';

const USERS_PATH = '/dashboard/admin/users';

/** The gateway and the console image must both offer the second page. */
export function UsersSectionNav() {
  const { portraits, portraitTitle } = useReports();
  if (!portraits || !portraitTitle) return null;
  const sections = [
    { href: USERS_PATH, label: 'Accounts' },
    { href: `${USERS_PATH}/portraits`, label: portraitTitle },
  ];
  return <AdminSectionNav ariaLabel="Users sections" rootPath={USERS_PATH} sections={sections} />;
}
