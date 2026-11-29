'use client';

import Link from 'next/link';
import { useSiteConfig } from '@/components/providers/SiteConfigProvider';
import { useT } from '@/components/providers/useT';
import { LANDING_ICON_TILE, SectionHeading } from './SectionHeading';

interface Resource {
  key: string;
  title: string;
  body: string;
  href: string;
  /** Another site, opened in a new tab; otherwise a page of this console. */
  external: boolean;
  icon: JSX.Element;
}

function Icon({ d }: { d: string }): JSX.Element {
  return (
    <svg
      className="h-5 w-5"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={1.8}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden
    >
      <path d={d} />
    </svg>
  );
}

/**
 * Where to go next: the deployment's docs, public stats, OpenInfra, status page
 * and source. Built from the same settings as the footer, so a deployment that
 * has none of them shows no section rather than dead links.
 */
export function Resources(): JSX.Element | null {
  const { branding, features, openinfraUrl } = useSiteConfig();
  const t = useT();

  const resources: Resource[] = [];
  if (branding.docsUrl) {
    resources.push({
      key: 'docs',
      title: t('landing.resources.docs_title', 'Documentation'),
      body: t('landing.resources.docs_body', 'Guides, models and API reference'),
      href: branding.docsUrl,
      external: true,
      icon: (
        <Icon d="M12 6.5C10.5 5 8 4.5 4 4.5v14c4 0 6.5.5 8 2 1.5-1.5 4-2 8-2v-14c-4 0-6.5.5-8 2zm0 0v14" />
      ),
    });
  }
  if (features.publicStats) {
    resources.push({
      key: 'stats',
      title: t('landing.resources.stats_title', 'Usage stats'),
      body: t('landing.resources.stats_body', 'Tokens, countries and clients, updated daily'),
      href: '/stats',
      external: false,
      icon: <Icon d="M4 20h16M7 16v-5M12 16V7M17 16v-8" />,
    });
  }
  if (features.openinfra) {
    resources.push({
      key: 'openinfra',
      title: t('landing.resources.openinfra_title', 'OpenInfra'),
      body: t('landing.resources.openinfra_body', 'Live view of the serving infrastructure'),
      href: openinfraUrl || '/openinfra',
      external: Boolean(openinfraUrl),
      icon: <Icon d="M4 5h16v6H4zM4 13h16v6H4zM8 8h.01M8 16h.01" />,
    });
  }
  if (branding.statusUrl) {
    resources.push({
      key: 'status',
      title: t('landing.resources.status_title', 'Status'),
      body: t('landing.resources.status_body', 'Uptime and incidents'),
      href: branding.statusUrl,
      external: true,
      icon: <Icon d="M3 12h4l2.5-6 5 12 2.5-6h4" />,
    });
  }
  if (branding.githubUrl) {
    resources.push({
      key: 'github',
      title: 'GitHub',
      body: t('landing.resources.github_body', 'Source, issues and releases'),
      href: branding.githubUrl,
      external: true,
      icon: (
        <Icon d="M15 22v-4a4.8 4.8 0 00-1-3.5c3 0 6-2 6-5.5.08-1.25-.27-2.48-1-3.5.28-1.15.28-2.35 0-3.5 0 0-1 0-3 1.5-2.64-.5-5.36-.5-8 0C6 2 5 2 5 2c-.3 1.15-.3 2.35 0 3.5A5.4 5.4 0 004 9c0 3.5 3 5.5 6 5.5-.39.49-.68 1.05-.85 1.65S8.93 17.38 9 18v4M9 18c-4.51 2-5-2-7-2" />
      ),
    });
  }

  if (resources.length === 0) return null;

  const cardClass =
    'group flex items-center gap-4 rounded-xl border border-gray-200 bg-white px-5 py-4 transition-colors duration-200 hover:border-crimson/30';
  const content = (r: Resource) => (
    <>
      <span className={`${LANDING_ICON_TILE} shrink-0`}>{r.icon}</span>
      <span className="min-w-0">
        <span className="block text-sm font-semibold text-gray-900 group-hover:text-crimson">
          {r.title}
        </span>
        <span className="mt-0.5 block text-sm text-gray-500">{r.body}</span>
      </span>
    </>
  );

  return (
    <section className="w-full py-12 sm:py-16" aria-labelledby="landing-resources">
      <SectionHeading
        id="landing-resources"
        eyebrow={t('landing.resources.eyebrow', 'Community')}
        title={t('landing.resources.title', 'Get involved')}
      />
      <ul className="mt-10 grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
        {resources.map((r) => (
          <li key={r.key}>
            {r.external ? (
              <a href={r.href} target="_blank" rel="noopener noreferrer" className={cardClass}>
                {content(r)}
                <span className="sr-only">
                  {t('common.opens_new_tab', ' (opens in a new tab)')}
                </span>
              </a>
            ) : (
              <Link href={r.href} prefetch={false} className={cardClass}>
                {content(r)}
              </Link>
            )}
          </li>
        ))}
      </ul>
    </section>
  );
}
