// @vitest-environment node
import { describe, expect, it, vi } from 'vitest';

// Next's permanentRedirect never returns: it throws, and the router follows
// it with a 308. Each move is for good, so none of these redirects is temporary.
const redirectMock = vi.hoisted(() =>
  vi.fn((url: string) => {
    throw new Error(`NEXT_PERMANENT_REDIRECT ${url}`);
  }),
);

vi.mock('next/navigation', () => ({ permanentRedirect: redirectMock }));

import AvailabilityPage from './availability/page';
import KeysPage from './keys/page';
import ModelsPage from './models/page';
import OverviewPage from './page';
import PerformancePage from './performance/page';
import QuotasPage from './quotas/page';

describe('the old Providers addresses', () => {
  it('land on the Routing sections that took the Providers tab in', () => {
    expect(() => OverviewPage()).toThrow(
      'NEXT_PERMANENT_REDIRECT /dashboard/admin/routing/providers',
    );
    expect(() => PerformancePage()).toThrow(
      'NEXT_PERMANENT_REDIRECT /dashboard/admin/routing/performance',
    );
  });

  it('land on the section of Providers that took each older page in', () => {
    expect(() => KeysPage()).toThrow(
      'NEXT_PERMANENT_REDIRECT /dashboard/admin/routing/providers#keys',
    );
    expect(() => QuotasPage()).toThrow(
      'NEXT_PERMANENT_REDIRECT /dashboard/admin/routing/providers#quotas',
    );
    // Availability is the registry's Routing column now.
    expect(() => AvailabilityPage()).toThrow(
      'NEXT_PERMANENT_REDIRECT /dashboard/admin/routing/providers',
    );
  });

  it('send Models to the Routing tab, where it moved', () => {
    expect(() => ModelsPage()).toThrow('NEXT_PERMANENT_REDIRECT /dashboard/admin/routing/models');
  });
});
