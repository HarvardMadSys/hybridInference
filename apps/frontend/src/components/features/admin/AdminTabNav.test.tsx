// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { SiteConfigProvider } from '@/components/providers/SiteConfigProvider';
import { buildTimeSiteConfig } from '@/config/site-config';
import { AdminTabNav } from './AdminTabNav';

let pathname = '/dashboard/admin/settings';

vi.mock('next/navigation', () => ({
  usePathname: () => pathname,
}));

describe('AdminTabNav', () => {
  afterEach(() => {
    cleanup();
    pathname = '/dashboard/admin/settings';
  });

  it('offers the Organizations tab unless the deployment has organizations off', () => {
    render(<AdminTabNav />);
    expect(screen.getByRole('link', { name: 'Organizations' })).toHaveAttribute(
      'href',
      '/dashboard/admin/organizations',
    );
    cleanup();

    render(
      <SiteConfigProvider
        initialConfig={{
          ...buildTimeSiteConfig,
          features: { ...buildTimeSiteConfig.features, organizations: false },
        }}
      >
        <AdminTabNav />
      </SiteConfigProvider>,
    );
    expect(screen.queryByRole('link', { name: 'Organizations' })).not.toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Users' })).toBeInTheDocument();
  });

  it('lists the admin tabs in order, and marks the one shown', () => {
    render(<AdminTabNav />);

    expect(
      screen.getAllByRole('link').map((link) => [link.textContent, link.getAttribute('href')]),
    ).toEqual([
      ['Users', '/dashboard/admin/users'],
      ['Organizations', '/dashboard/admin/organizations'],
      ['Recent Requests', '/dashboard/admin/requests'],
      ['Providers', '/dashboard/admin/providers'],
      ['Routing', '/dashboard/admin/routing'],
      ['Experiments', '/dashboard/admin/experiments'],
      ['Batches', '/dashboard/admin/batches'],
      ['Log', '/dashboard/admin/log'],
      ['Announcements', '/dashboard/admin/announcements'],
      ['Analytics', '/dashboard/admin/analytics'],
      ['Settings', '/dashboard/admin/settings'],
    ]);
    expect(screen.getByRole('link', { name: 'Settings' })).toHaveAttribute('aria-current', 'page');
  });

  it('marks Providers as the tab shown on each of its sections', () => {
    for (const path of ['/dashboard/admin/providers', '/dashboard/admin/providers/performance']) {
      pathname = path;
      render(<AdminTabNav />);
      expect(screen.getByRole('link', { name: 'Providers' })).toHaveAttribute(
        'aria-current',
        'page',
      );
      cleanup();
    }
  });

  it('marks Routing as the tab shown on its routes and on its models', () => {
    for (const path of ['/dashboard/admin/routing', '/dashboard/admin/routing/models']) {
      pathname = path;
      render(<AdminTabNav />);
      expect(screen.getByRole('link', { name: 'Routing' })).toHaveAttribute('aria-current', 'page');
      cleanup();
    }
  });

  it('marks Experiments as the tab shown on the experiments and on their results', () => {
    for (const path of ['/dashboard/admin/experiments', '/dashboard/admin/experiments/results']) {
      pathname = path;
      render(<AdminTabNav />);
      expect(screen.getByRole('link', { name: 'Experiments' })).toHaveAttribute(
        'aria-current',
        'page',
      );
      expect(screen.getByRole('link', { name: 'Routing' })).not.toHaveAttribute('aria-current');
      cleanup();
    }
  });
});
