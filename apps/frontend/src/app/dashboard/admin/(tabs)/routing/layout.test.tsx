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

  it('shows the section control above every Routing page', () => {
    render(
      <RoutingLayout>
        <OtherPage />
      </RoutingLayout>,
    );
    expect(screen.getByRole('navigation', { name: 'Routing sections' })).toBeInTheDocument();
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
