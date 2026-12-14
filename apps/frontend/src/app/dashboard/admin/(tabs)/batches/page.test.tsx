// @vitest-environment jsdom
import { cleanup, render } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

const search = vi.hoisted(() => ({ params: new URLSearchParams() }));

vi.mock('next/navigation', () => ({ useSearchParams: () => search.params }));
vi.mock('@/components/features/admin/BatchesTab', () => ({ BatchesTab: vi.fn(() => null) }));

import { BatchesTab } from '@/components/features/admin/BatchesTab';
import { batchDetailsHref } from '@/components/features/admin/batchRoutes';

import Page from './page';

describe('Batches → Batches', () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it('opens the details of the batch its address names, as the Request log links it', () => {
    const link = new URL(batchDetailsHref('batch_a b'), 'https://console.test');
    expect(link.pathname).toBe('/dashboard/admin/batches');
    search.params = link.searchParams;
    render(<Page />);

    expect(vi.mocked(BatchesTab).mock.calls[0][0]).toEqual({ initialBatchId: 'batch_a b' });
  });

  it('opens no batch without one', () => {
    search.params = new URLSearchParams();
    render(<Page />);

    expect(vi.mocked(BatchesTab).mock.calls[0][0]).toEqual({ initialBatchId: '' });
  });
});
