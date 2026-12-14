import { beforeEach, describe, expect, it, vi } from 'vitest';

import { fetchWithAuth } from '../client';
import { listAllBatches, listMyBatches } from '../batches';

vi.mock('../client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../client')>();
  return { ...actual, fetchWithAuth: vi.fn() };
});

function answer(category: string | null): Response {
  const body = {
    object: 'list',
    data: [{ id: 'batch_1', status: 'completed' }],
    has_more: false,
    last_id: 'batch_1',
    category,
  };
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { 'content-type': 'application/json' },
  });
}

/** The query string of the one request made. */
function sentParams(): Record<string, string> {
  const path = vi.mocked(fetchWithAuth).mock.calls[0][1] as string;
  return Object.fromEntries(new URL(path, 'http://console.test').searchParams);
}

beforeEach(() => vi.mocked(fetchWithAuth).mockReset());

describe('listMyBatches', () => {
  it('asks for the category and the search it is given', async () => {
    vi.mocked(fetchWithAuth).mockResolvedValueOnce(answer('issues'));
    const page = await listMyBatches('batch_0', 20, { category: 'issues', q: ' nightly ' });
    expect(page.data).toHaveLength(1);
    expect(sentParams()).toEqual({
      limit: '20',
      after: 'batch_0',
      category: 'issues',
      q: 'nightly',
    });
  });

  it('asks for no category when none is chosen', async () => {
    vi.mocked(fetchWithAuth).mockResolvedValueOnce(answer(null));
    await listMyBatches(null, 20, { category: '', q: '  ' });
    expect(sentParams()).toEqual({ limit: '20' });
  });
});

describe('listAllBatches', () => {
  it('asks for every open batch of one owner at once', async () => {
    vi.mocked(fetchWithAuth).mockResolvedValueOnce(answer('processing'));
    await listAllBatches({ userId: 'u1', category: 'processing', limit: 500 });
    expect(sentParams()).toEqual({ limit: '500', user_id: 'u1', category: 'processing' });
  });

  it('asks for no category when none is chosen', async () => {
    vi.mocked(fetchWithAuth).mockResolvedValueOnce(answer(null));
    await listAllBatches({ category: '', after: 'batch_9' });
    expect(sentParams()).toEqual({ limit: '50', after: 'batch_9' });
  });
});
