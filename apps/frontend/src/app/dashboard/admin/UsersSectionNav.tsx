'use client';

import { AdminSectionNav } from './AdminSectionNav';

const USERS_PATH = '/dashboard/admin/users';

/** The Users tab's pages. Each has its own address, so a link opens it. */
const SECTIONS = [
  { href: USERS_PATH, label: 'Accounts' },
  { href: `${USERS_PATH}/portraits`, label: 'Portraits' },
] as const;

/** The segmented control above every Users page. */
export function UsersSectionNav() {
  return <AdminSectionNav ariaLabel="Users sections" rootPath={USERS_PATH} sections={SECTIONS} />;
}
