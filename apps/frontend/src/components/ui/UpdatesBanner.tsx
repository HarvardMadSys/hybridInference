'use client';

import { useEffect, useState } from 'react';
import { getPublicSiteUpdates, type PublicSiteUpdate } from '@/lib/api/updates';
import { useBranding } from '@/components/providers/SiteConfigProvider';
import { useT } from '@/components/providers/useT';

export function UpdatesBanner(): JSX.Element | null {
  const { storageKeyPrefix } = useBranding();
  const t = useT();
  const dismissKey = `${storageKeyPrefix}:dismissed-banner`;
  const [banner, setBanner] = useState<PublicSiteUpdate | null>(null);
  // Carries the Markdown renderer, which a page without an announcement has no use for.
  const [BannerBody, setBannerBody] = useState<typeof import('./UpdatesBannerBody').default>();
  const [dismissed, setDismissed] = useState(true);

  useEffect(() => {
    let active = true;
    void getPublicSiteUpdates()
      .then(async ({ banner: published }) => {
        // Banners are dismissed per-id, so publishing a new banner re-shows it.
        if (!published || localStorage.getItem(dismissKey) === published.id) return;
        // The renderer first, so the banner appears once and whole. Not through
        // `next/dynamic`, which draws an empty body before the loaded one.
        const loaded = published.body && (await import('./UpdatesBannerBody'));
        if (!active) return;
        if (loaded) setBannerBody(() => loaded.default);
        setBanner(published);
        setDismissed(false);
      })
      .catch(() => {
        // The renderer did not load: no banner, rather than a broken page.
      });
    return () => {
      active = false;
    };
  }, [dismissKey]);

  if (!banner || dismissed) return null;

  function dismiss() {
    if (banner) localStorage.setItem(dismissKey, banner.id);
    setDismissed(true);
  }

  return (
    <div className="relative w-full rounded-2xl border border-crimson/20 bg-crimson/5 px-5 py-3 pr-12 text-sm text-gray-800 shadow-subtle">
      <div className="flex flex-wrap items-baseline gap-x-2 gap-y-1">
        <span className="font-semibold text-crimson">{banner.title}</span>
        {banner.body && BannerBody && (
          <span className="[&_a]:text-crimson [&_a]:underline">
            <BannerBody text={banner.body} />
          </span>
        )}
        {banner.link_url && (
          <a
            href={banner.link_url}
            target="_blank"
            rel="noopener noreferrer"
            className="font-medium text-crimson underline"
          >
            {banner.link_label || t('chrome.updates.learn_more', 'Learn more')}
          </a>
        )}
      </div>
      <button
        type="button"
        onClick={dismiss}
        aria-label={t('chrome.updates.dismiss', 'Dismiss announcement')}
        className="absolute right-3 top-1/2 -translate-y-1/2 rounded-md p-1 text-crimson/60 transition-colors hover:bg-crimson/10 hover:text-crimson"
      >
        <svg className="h-4 w-4" viewBox="0 0 20 20" fill="currentColor" aria-hidden>
          <path d="M6.28 5.22a.75.75 0 0 0-1.06 1.06L8.94 10l-3.72 3.72a.75.75 0 1 0 1.06 1.06L10 11.06l3.72 3.72a.75.75 0 1 0 1.06-1.06L11.06 10l3.72-3.72a.75.75 0 0 0-1.06-1.06L10 8.94 6.28 5.22Z" />
        </svg>
      </button>
    </div>
  );
}
