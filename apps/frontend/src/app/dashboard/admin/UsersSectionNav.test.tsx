// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, render, screen, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { UsersSectionNav } from './UsersSectionNav';

let pathname = '/dashboard/admin/users';

vi.mock('next/navigation', () => ({
  usePathname: () => pathname,
}));

function current() {
  const nav = screen.getByRole('navigation', { name: 'Users sections' });
  return within(nav)
    .getAllByRole('link')
    .filter((link) => link.getAttribute('aria-current') === 'page')
    .map((link) => link.textContent);
}

describe('UsersSectionNav', () => {
  afterEach(() => {
    cleanup();
  });

  it('links to the accounts and the portraits', () => {
    render(<UsersSectionNav />);
    const nav = screen.getByRole('navigation', { name: 'Users sections' });
    expect(
      within(nav)
        .getAllByRole('link')
        .map((link) => [link.textContent, link.getAttribute('href')]),
    ).toEqual([
      ['Accounts', '/dashboard/admin/users'],
      ['Portraits', '/dashboard/admin/users/portraits'],
    ]);
  });

  it('marks only the page being shown', () => {
    pathname = '/dashboard/admin/users';
    render(<UsersSectionNav />);
    expect(current()).toEqual(['Accounts']);
    cleanup();

    pathname = '/dashboard/admin/users/portraits';
    render(<UsersSectionNav />);
    expect(current()).toEqual(['Portraits']);
  });
});
