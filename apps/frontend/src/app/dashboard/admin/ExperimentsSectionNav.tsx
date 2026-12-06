'use client';

import Link from 'next/link';
import { usePathname } from 'next/navigation';

import {
  EXPERIMENT_RESULTS_PATH,
  EXPERIMENTS_TAB_PATH,
} from '@/components/features/admin/experimentRoutes';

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
  const pathname = usePathname() ?? '';
  return (
    <nav
      aria-label="Experiments sections"
      className="mb-4 inline-flex overflow-hidden rounded-lg border border-gray-200 bg-white"
    >
      {SECTIONS.map(({ href, label }) => {
        // Experiments owns only its own address; Results also owns the
        // addresses below it.
        const isActive =
          pathname === href || (href !== EXPERIMENTS_TAB_PATH && pathname.startsWith(`${href}/`));
        return (
          <Link
            key={href}
            href={href}
            prefetch={false}
            aria-current={isActive ? 'page' : undefined}
            className={`px-3.5 py-1.5 text-[13px] font-medium transition focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-gray-400 ${
              isActive ? 'bg-gray-900 text-white' : 'text-gray-600 hover:bg-gray-50'
            }`}
          >
            {label}
          </Link>
        );
      })}
    </nav>
  );
}
