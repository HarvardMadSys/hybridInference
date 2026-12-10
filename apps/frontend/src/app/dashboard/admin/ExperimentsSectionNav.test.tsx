// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, render, screen, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { ExperimentsSectionNav } from './ExperimentsSectionNav';

let pathname = '/dashboard/admin/experiments';

vi.mock('next/navigation', () => ({
  usePathname: () => pathname,
}));

function current() {
  const nav = screen.getByRole('navigation', { name: 'Experiments sections' });
  return within(nav)
    .getAllByRole('link')
    .filter((link) => link.getAttribute('aria-current') === 'page')
    .map((link) => link.textContent);
}

describe('ExperimentsSectionNav', () => {
  afterEach(() => {
    cleanup();
  });

  it('links to the experiments and to their results', () => {
    render(<ExperimentsSectionNav />);

    const nav = screen.getByRole('navigation', { name: 'Experiments sections' });
    expect(
      within(nav)
        .getAllByRole('link')
        .map((link) => [link.textContent, link.getAttribute('href')]),
    ).toEqual([
      ['Experiments', '/dashboard/admin/experiments'],
      ['Results', '/dashboard/admin/experiments/results'],
    ]);
  });

  it('marks only the page being shown', () => {
    for (const [path, shown] of [
      ['/dashboard/admin/experiments', 'Experiments'],
      ['/dashboard/admin/experiments/results', 'Results'],
      // An address below Results is still Results.
      ['/dashboard/admin/experiments/results/anything', 'Results'],
    ]) {
      pathname = path;
      render(<ExperimentsSectionNav />);
      expect(current()).toEqual([shown]);
      cleanup();
    }
  });
});
