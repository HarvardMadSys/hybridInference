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
});
