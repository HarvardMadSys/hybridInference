'use client';

import { useRef } from 'react';
import Link from 'next/link';
import { usePathname } from 'next/navigation';

import { useRevealCurrent } from '@/components/ui/useRevealCurrent';

export interface AdminSectionItem {
  readonly href: string;
  readonly label: string;
}

/**
 * Segmented link navigation shared across multi-page Admin tabs.
 *
 * The tab's root section owns only its exact address; every sibling section
 * also owns nested paths beneath its address.
 */
export function AdminSectionNav({
  ariaLabel,
  rootPath,
  sections,
  focusRing = false,
  scrollable = false,
}: {
  ariaLabel: string;
  rootPath: string;
  sections: readonly AdminSectionItem[];
  focusRing?: boolean;
  scrollable?: boolean;
}) {
  const pathname = usePathname() ?? '';
  const scrollerRef = useRef<HTMLElement>(null);

  useRevealCurrent(scrollerRef, scrollable ? pathname : '');

  const focusClass = focusRing
    ? ' focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-gray-400'
    : '';
  const wrapClass = scrollable ? 'whitespace-nowrap ' : '';

  const links = sections.map(({ href, label }) => {
    const isActive = pathname === href || (href !== rootPath && pathname.startsWith(`${href}/`));
    return (
      <Link
        key={href}
        href={href}
        prefetch={false}
        aria-current={isActive ? 'page' : undefined}
        className={`${wrapClass}px-3.5 py-1.5 text-[13px] font-medium transition${focusClass} ${
          isActive ? 'bg-gray-900 text-white' : 'text-gray-600 hover:bg-gray-50'
        }`}
      >
        {label}
      </Link>
    );
  });

  if (scrollable) {
    return (
      // The padding keeps focus rings inside the scroller; the negative top
      // margin takes it back, so the control sits where the other tabs' does.
      <nav
        ref={scrollerRef}
        aria-label={ariaLabel}
        className="-mx-1 -mt-1 mb-3 overflow-x-auto px-1 py-1 [scrollbar-width:thin]"
      >
        <div className="inline-flex w-max overflow-hidden rounded-lg border border-gray-200 bg-white">
          {links}
        </div>
      </nav>
    );
  }

  return (
    <nav
      aria-label={ariaLabel}
      className="mb-4 inline-flex overflow-hidden rounded-lg border border-gray-200 bg-white"
    >
      {links}
    </nav>
  );
}
