// @vitest-environment jsdom
import { cleanup, render } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

const search = vi.hoisted(() => ({ params: new URLSearchParams() }));

vi.mock('next/navigation', () => ({ useSearchParams: () => search.params }));
vi.mock('../../RoutingTab', () => ({ RoutingTab: vi.fn(() => null) }));

import { routingModelPath } from '@/components/features/admin/routingRoutes';

import { RoutingTab } from '../../RoutingTab';
import Page from './page';

describe('Routing → Routes', () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it('opens on the model its address names, as a model card on Models links it', () => {
    const link = new URL(routingModelPath('org/chat a'), 'https://console.test');
    expect(link.pathname).toBe('/dashboard/admin/routing');
    search.params = link.searchParams;
    render(<Page />);

    expect(vi.mocked(RoutingTab).mock.calls[0][0]).toEqual({ initialModel: 'org/chat a' });
  });

  it('opens on no model in particular without one', () => {
    search.params = new URLSearchParams();
    render(<Page />);

    expect(vi.mocked(RoutingTab).mock.calls[0][0]).toEqual({ initialModel: '' });
  });
});
