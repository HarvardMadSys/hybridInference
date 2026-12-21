'use client';

import {
  EXPERIMENT_RESULTS_PATH,
  EXPERIMENTS_TAB_PATH,
} from '@/components/features/admin/experimentRoutes';
import { AdminSectionNav } from './AdminSectionNav';

/**
 * The Experiments tab's pages: the experiments, where each is created, edited,
 * started and stopped under the kill switch every experiment shares, and the
 * results of one experiment. Each has its own address, so a link opens it.
 */
const SECTIONS = [
  { href: EXPERIMENTS_TAB_PATH, label: 'Experiments' },
  { href: EXPERIMENT_RESULTS_PATH, label: 'Results' },
] as const;

/** The segmented control above every Experiments page. */
export function ExperimentsSectionNav() {
  return (
    <AdminSectionNav
      ariaLabel="Experiments sections"
      rootPath={EXPERIMENTS_TAB_PATH}
      sections={SECTIONS}
      focusRing
    />
  );
}
