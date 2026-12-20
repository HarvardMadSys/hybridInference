'use client';

import { AdminSectionNav } from './AdminSectionNav';

const ANALYTICS_PATH = '/dashboard/admin/analytics';

/** The Analytics tab's pages. Each has its own address, so a link opens it. */
const SECTIONS = [
  { href: ANALYTICS_PATH, label: 'Overview' },
  { href: `${ANALYTICS_PATH}/geo`, label: 'Request origins' },
] as const;

/** The segmented control above every Analytics page. */
export function AnalyticsSectionNav() {
  return (
    <AdminSectionNav ariaLabel="Analytics sections" rootPath={ANALYTICS_PATH} sections={SECTIONS} />
  );
}
