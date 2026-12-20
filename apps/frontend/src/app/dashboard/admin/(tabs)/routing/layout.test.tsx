// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { useProviderSelection } from '@/components/features/admin/providerSelection';

import RoutingLayout from './layout';

let pathname = '/dashboard/admin/routing/providers';

vi.mock('next/navigation', () => ({
  usePathname: () => pathname,
}));
vi.mock('@/components/ui/revealHorizontally', () => ({ revealHorizontally: vi.fn() }));

/** Stands in for Providers: asks Keys for a provider, as "Manage keys" does. */
function ProvidersPage() {
  const { request } = useProviderSelection();
  return (
    <button type="button" onClick={() => request('zai')}>
      Manage keys
    </button>
  );
}

/** Stands in for any other Routing page, or Providers shown again: reads what Keys keeps. */
function OtherPage() {
  const { provider } = useProviderSelection();
  return <p>Keys shows {provider || 'nothing'}</p>;
}

describe('the Routing layout', () => {
  afterEach(cleanup);

  it('opens Nimbus between Providers and Performance', () => {
    pathname = '/dashboard/admin/routing/nimbus';
    render(
      <RoutingLayout>
        <OtherPage />
      </RoutingLayout>,
    );
    const links = screen.getAllByRole('link');
    expect(links.map((link) => link.textContent)).toEqual([
      'Routes',
      'Models',
      'Providers',
      'Nimbus',
      'Performance',
    ]);
    expect(links[3]).toHaveAttribute('aria-current', 'page');
    expect(links[3]).toHaveAttribute('href', pathname);
    pathname = '/dashboard/admin/routing/providers';
  });

  it('keeps the provider Keys shows while its pages come and go', () => {
    const { rerender } = render(
      <RoutingLayout>
        <ProvidersPage />
      </RoutingLayout>,
    );
    fireEvent.click(screen.getByRole('button', { name: 'Manage keys' }));

    // A visit to Performance: the layout stays mounted, its page changes.
    pathname = '/dashboard/admin/routing/performance';
    rerender(
      <RoutingLayout>
        <OtherPage />
      </RoutingLayout>,
    );
    expect(screen.getByText('Keys shows zai')).toBeInTheDocument();
  });
});
