import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Profiler } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { SiteConfigProvider } from '@/components/providers/SiteConfigProvider';
import { buildTimeSiteConfig } from '@/config/site-config';

const getPublicSiteUpdates = vi.fn();

vi.mock('@/lib/api/updates', () => ({
  getPublicSiteUpdates: () => getPublicSiteUpdates(),
}));

import { UpdatesBanner } from './UpdatesBanner';
// Loaded here, not on demand inside a test: loading the Markdown renderer can
// outlast the second that `findBy` waits.
import './UpdatesBannerBody';

describe('UpdatesBanner', () => {
  afterEach(() => {
    cleanup();
    localStorage.clear();
    getPublicSiteUpdates.mockReset();
  });

  it('appears once and whole', async () => {
    getPublicSiteUpdates.mockResolvedValue({
      banner: { id: 'b', title: 'Maintenance', body: 'Tonight at **ten**.', link_url: '' },
      updates: [],
    });

    const drawn: string[] = [];
    render(
      <SiteConfigProvider initialConfig={buildTimeSiteConfig}>
        <Profiler id="banner" onRender={() => drawn.push(document.body.textContent ?? '')}>
          <UpdatesBanner />
        </Profiler>
      </SiteConfigProvider>,
    );

    expect(await screen.findByText('ten')).toBeInTheDocument();
    expect(drawn.filter((text) => text && !text.includes('Tonight at ten.'))).toEqual([]);
  });
});

describe('UpdatesBanner runtime storage namespace', () => {
  beforeEach(() => {
    localStorage.clear();
    getPublicSiteUpdates.mockResolvedValue({
      banner: {
        id: 'runtime-banner',
        title: 'Runtime announcement',
        body: '',
        link_url: '',
        link_label: '',
      },
      updates: [],
    });
  });

  afterEach(() => {
    cleanup();
    getPublicSiteUpdates.mockReset();
  });

  it('reads and writes the runtime prefix while keeping the configured namespace stable', async () => {
    const runtimeConfig = {
      ...buildTimeSiteConfig,
      branding: {
        ...buildTimeSiteConfig.branding,
        storageKeyPrefix: 'runtime-prefix',
      },
    };

    render(
      <SiteConfigProvider initialConfig={runtimeConfig}>
        <UpdatesBanner />
      </SiteConfigProvider>,
    );

    fireEvent.click(await screen.findByRole('button', { name: 'Dismiss announcement' }));

    expect(localStorage.getItem('runtime-prefix:dismissed-banner')).toBe('runtime-banner');
    expect(
      localStorage.getItem(`${buildTimeSiteConfig.branding.storageKeyPrefix}:dismissed-banner`),
    ).toBeNull();
  });
});
