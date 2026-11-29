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

  it('shows routing as a top-level admin tab', () => {
    render(<AdminTabNav />);

    expect(screen.getByRole('link', { name: 'Providers' })).toHaveAttribute(
      'href',
      '/dashboard/admin/providers',
    );
    expect(screen.getByRole('link', { name: 'Routing' })).toHaveAttribute(
      'href',
      '/dashboard/admin/routing',
    );
    expect(screen.getByRole('link', { name: 'Settings' })).toHaveAttribute(
      'href',
      '/dashboard/admin/settings',
    );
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

  it('keeps the model configuration under Providers, not as a tab of its own', () => {
    render(<AdminTabNav />);

    expect(screen.queryByRole('link', { name: 'Models' })).not.toBeInTheDocument();
    const names = screen.getAllByRole('link').map((link) => link.textContent);
    expect(names.slice(names.indexOf('Providers'), names.indexOf('Routing') + 1)).toEqual([
      'Providers',
      'Routing',
    ]);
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

  it('keeps Token Usage under Analytics, not as a tab of its own', () => {
    render(<AdminTabNav />);

    expect(screen.getByRole('link', { name: 'Analytics' })).toHaveAttribute(
      'href',
      '/dashboard/admin/analytics',
    );
    expect(screen.queryByRole('link', { name: 'Token Usage' })).not.toBeInTheDocument();
  });

  it('consolidates updates and broadcast email under an Announcements tab', () => {
    render(<AdminTabNav />);

    expect(screen.getByRole('link', { name: 'Announcements' })).toHaveAttribute(
      'href',
      '/dashboard/admin/announcements',
    );
    expect(screen.queryByRole('link', { name: 'Updates' })).not.toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'Broadcast Email' })).not.toBeInTheDocument();
  });

  it('has one Settings tab for configuration and runtime settings alike', () => {
    render(<AdminTabNav />);

    expect(screen.getByRole('link', { name: 'Settings' })).toHaveAttribute('aria-current', 'page');
    expect(screen.queryByRole('link', { name: 'Configuration' })).not.toBeInTheDocument();
  });

  it('renames the audit tab to a top-level Log tab', () => {
    render(<AdminTabNav />);

    expect(screen.getByRole('link', { name: 'Log' })).toHaveAttribute(
      'href',
      '/dashboard/admin/log',
    );
    expect(screen.queryByRole('link', { name: 'Audit Log' })).not.toBeInTheDocument();
  });
});
