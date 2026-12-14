// @vitest-environment jsdom
import { cleanup, render } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

const search = vi.hoisted(() => ({ params: new URLSearchParams() }));

vi.mock('next/navigation', () => ({ useSearchParams: () => search.params }));
vi.mock('@/components/features/admin/RequestsTab', () => ({ RequestsTab: vi.fn(() => null) }));

import { RequestsTab } from '@/components/features/admin/RequestsTab';
import { batchModelErrorsHref, batchRequestLogHref } from '@/components/features/admin/batchRoutes';

import Page from './page';

/** What the page passes the request log when opened at `href`. */
function openedAt(href: string) {
  const link = new URL(href, 'https://console.test');
  expect(link.pathname).toBe('/dashboard/admin/batches/requests');
  search.params = link.searchParams;
  render(<Page />);
  return vi.mocked(RequestsTab).mock.calls[0][0];
}

describe('Batches → Request log', () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it('opens on the errors of the model a "See the errors" link names', () => {
    expect(openedAt(batchModelErrorsHref('google/gemma-3-4b-it'))).toEqual({
      source: 'batch',
      initialBatchId: '',
      initialModel: 'google/gemma-3-4b-it',
      initialOutcome: 'errors',
      initialWindowStart: '',
      initialWindowEnd: '',
    });
  });

  it('opens on the errors of one batch the address names', () => {
    expect(openedAt(`${batchRequestLogHref('batch_a b')}&outcome=errors`)).toEqual(
      expect.objectContaining({
        initialBatchId: 'batch_a b',
        initialModel: '',
        initialOutcome: 'errors',
      }),
    );
  });

  it('opens on every attempt of a batch from its details', () => {
    expect(openedAt(batchRequestLogHref('batch_a'))).toEqual(
      expect.objectContaining({ initialBatchId: 'batch_a', initialModel: '', initialOutcome: '' }),
    );
  });
});
