// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, render, screen, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { RoutingSectionNav } from './RoutingSectionNav';

let pathname = '/dashboard/admin/routing';

vi.mock('next/navigation', () => ({
  usePathname: () => pathname,
}));

const revealMock = vi.hoisted(() => vi.fn());
vi.mock('@/components/ui/revealHorizontally', () => ({ revealHorizontally: revealMock }));

function current() {
  const nav = screen.getByRole('navigation', { name: 'Routing sections' });
  return within(nav)
    .getAllByRole('link')
    .filter((link) => link.getAttribute('aria-current') === 'page')
    .map((link) => link.textContent);
}

describe('RoutingSectionNav', () => {
  afterEach(() => {
    cleanup();
    revealMock.mockClear();
  });

  it('links to the routes, the model catalog, the providers and their performance', () => {
    render(<RoutingSectionNav />);

    const nav = screen.getByRole('navigation', { name: 'Routing sections' });
    expect(
      within(nav)
        .getAllByRole('link')
        .map((link) => [link.textContent, link.getAttribute('href')]),
    ).toEqual([
      ['Routes', '/dashboard/admin/routing'],
      ['Models', '/dashboard/admin/routing/models'],
      ['Providers', '/dashboard/admin/routing/providers'],
      ['Performance', '/dashboard/admin/routing/performance'],
    ]);
  });

  it('marks only the page being shown', () => {
    for (const [path, shown] of [
      ['/dashboard/admin/routing', 'Routes'],
      ['/dashboard/admin/routing/models', 'Models'],
      ['/dashboard/admin/routing/providers', 'Providers'],
      ['/dashboard/admin/routing/performance', 'Performance'],
      // An address below a section is still that section.
      ['/dashboard/admin/routing/models/anything', 'Models'],
      ['/dashboard/admin/routing/performance/anything', 'Performance'],
    ]) {
      pathname = path;
      render(<RoutingSectionNav />);
      expect(current()).toEqual([shown]);
      cleanup();
    }
  });

  it('brings the section shown into view on a narrow screen', () => {
    pathname = '/dashboard/admin/routing/performance';
    render(<RoutingSectionNav />);

    const nav = screen.getByRole('navigation', { name: 'Routing sections' });
    expect(revealMock).toHaveBeenCalledWith(
      nav,
      within(nav).getByRole('link', { name: 'Performance' }),
    );
  });
});
