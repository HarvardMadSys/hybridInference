'use client';

import Link from 'next/link';
import { usePathname } from 'next/navigation';

const USERS_PATH = '/dashboard/admin/users';

/** The Users tab's pages. Each has its own address, so a link opens it. */
const SECTIONS = [
  { href: USERS_PATH, label: 'Accounts' },
  { href: `${USERS_PATH}/portraits`, label: 'Portraits' },
] as const;

/** The segmented control above every Users page. */
export function UsersSectionNav() {
  const pathname = usePathname() ?? '';
  return (
    <nav
      aria-label="Users sections"
      className="mb-4 inline-flex overflow-hidden rounded-lg border border-gray-200 bg-white"
    >
      {SECTIONS.map(({ href, label }) => {
        // The account list owns only its own address; every other page also
        // owns the addresses below it.
        const isActive =
          pathname === href || (href !== USERS_PATH && pathname.startsWith(`${href}/`));
        return (
          <Link
            key={href}
            href={href}
            prefetch={false}
            aria-current={isActive ? 'page' : undefined}
            className={`px-3.5 py-1.5 text-[13px] font-medium transition ${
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
