import '@testing-library/jest-dom/vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { Profiler } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { Updates } from './Updates';
// Loaded here, not on demand inside a test: loading the Markdown renderer can
// outlast the second that `findBy` waits.
import './UpdateBody';

const getPublicSiteUpdates = vi.fn();

vi.mock('@/lib/api/updates', () => ({
  getPublicSiteUpdates: () => getPublicSiteUpdates(),
}));

describe('Updates', () => {
  afterEach(() => {
    cleanup();
    vi.doUnmock('react-markdown');
  });

  beforeEach(() => {
    getPublicSiteUpdates.mockReset();
  });

  it('renders published feed entries newest-first as returned', async () => {
    getPublicSiteUpdates.mockResolvedValue({
      banner: null,
      updates: [
        {
          id: '1',
          title: 'Llama 4 is live',
          body: 'Try it **now**.',
          link_url: 'https://example.com',
          link_label: 'Docs',
          created_at: '2026-06-01T00:00:00Z',
        },
      ],
    });

    render(<Updates />);

    expect(await screen.findByText('Llama 4 is live')).toBeInTheDocument();
    expect(screen.getByText('Latest updates')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Docs' })).toHaveAttribute(
      'href',
      'https://example.com',
    );
  });

  it('loads the Markdown renderer only for an update with a body', async () => {
    const renderer = vi.fn(() => ({ default: ({ children }: { children: string }) => children }));
    vi.doMock('react-markdown', renderer);
    vi.resetModules();
    const { Updates: FreshUpdates } = await import('./Updates');
    const update = { id: '1', title: 'Llama 4 is live', created_at: '2026-06-01T00:00:00Z' };

    getPublicSiteUpdates.mockResolvedValue({ banner: null, updates: [{ ...update, body: '' }] });
    const { unmount } = render(<FreshUpdates />);
    expect(await screen.findByText('Llama 4 is live')).toBeInTheDocument();
    expect(renderer).not.toHaveBeenCalled();
    unmount();

    getPublicSiteUpdates.mockResolvedValue({
      banner: null,
      updates: [{ ...update, body: 'Try it now.' }],
    });
    const drawn: string[] = [];
    render(
      <Profiler id="updates" onRender={() => drawn.push(document.body.textContent ?? '')}>
        <FreshUpdates />
      </Profiler>,
    );
    expect(await screen.findByText('Try it now.')).toBeInTheDocument();
    expect(renderer).toHaveBeenCalled();
    // The section waited for it: it never stood there without its text.
    expect(drawn.filter((text) => text && !text.includes('Try it now.'))).toEqual([]);
  });
});
