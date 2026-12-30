import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const fetchWithAuth = vi.hoisted(() => vi.fn());
vi.mock('@/lib/api/client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api/client')>()),
  fetchWithAuth,
}));
// A full listing of a thousand rows is slow to draw here.
vi.mock('@/lib/api/batches', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api/batches')>()),
  MAX_LISTED_SOURCE_FILES: 200,
}));

import { SourceFilesPanel } from './SourceFilesPanel';

let stored = 0;

/** The gateway: the newest `limit` files (100 unless asked), and whether there are more. */
function gateway(_base: string, path: string): Response {
  const limit = Number(new URL(path, 'http://console').searchParams.get('limit') ?? 100);
  const data = Array.from({ length: Math.min(limit, stored) }, (_, i) => ({
    id: `file-${i + 1}`,
    filename: `source-${i + 1}.jsonl`,
    bytes: 1,
    created_at: 1,
    expires_at: null,
    sha256: null,
    line_count: 1,
  }));
  return Response.json({
    data,
    has_more: stored > limit,
    usage: { stored_bytes: stored, uploads_last_hour: 0 },
    files_max_total_bytes: 1000,
  });
}

beforeEach(() => {
  fetchWithAuth.mockReset().mockImplementation(async (base, path) => gateway(base, path));
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('SourceFilesPanel', () => {
  it('shows the files past the first hundred on request', async () => {
    stored = 150;
    render(<SourceFilesPanel />);
    expect(await screen.findByText('source-100.jsonl')).toBeInTheDocument();
    expect(screen.queryByText('source-101.jsonl')).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Show more' }));

    expect(await screen.findByText('source-150.jsonl')).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Show more' })).toBeNull());
  });

  it('asks again when loading more failed', async () => {
    stored = 150;
    render(<SourceFilesPanel />);
    await screen.findByText('source-100.jsonl');
    fetchWithAuth.mockRejectedValueOnce(new Error('gateway restarting'));
    fireEvent.click(screen.getByText('Show more'));
    expect(await screen.findByRole('alert')).toBeInTheDocument();

    fireEvent.click(screen.getByText('Show more'));
    expect(await screen.findByText('source-150.jsonl')).toBeInTheDocument();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('keeps the longer listing when a file is deleted while it loads', async () => {
    stored = 150;
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    let deleted = () => {};
    fetchWithAuth.mockImplementation(async (base, path, init) => {
      if (init?.method !== 'DELETE') return gateway(base, path);
      await new Promise<void>((resolve) => (deleted = resolve));
      return Response.json({ id: 'file-1', deleted: true });
    });
    render(<SourceFilesPanel />);
    fireEvent.click((await screen.findAllByText('Delete'))[0]);
    fireEvent.click(screen.getByText('Show more'));
    await screen.findByText('source-150.jsonl');

    const before = fetchWithAuth.mock.calls.length;
    deleted();
    await waitFor(() => expect(fetchWithAuth.mock.calls.length).toBe(before + 1));
    expect(fetchWithAuth.mock.lastCall?.[1]).toBe('/user/batch-files?limit=200');
  });

  it('says so when more files are stored than the gateway lists', async () => {
    stored = 201;
    render(<SourceFilesPanel />);
    fireEvent.click(await screen.findByText('Show more'));
    await screen.findByText('source-200.jsonl');

    expect(screen.queryByText('Show more')).toBeNull();
    expect(screen.getByText(/Only your newest 200 files are listed/)).toBeInTheDocument();
  });
});
