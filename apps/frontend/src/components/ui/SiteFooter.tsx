'use client';

import Link from 'next/link';
import { Fragment } from 'react';
import { BuildInfo, hasBuildInfo } from '@/components/ui/BuildInfo';
import { useBranding, useSiteConfig } from '@/components/providers/SiteConfigProvider';
import { useT } from '@/components/providers/useT';
import { useConsoleWidth } from '@/components/ui/consoleWidth';

export function SiteFooter(): JSX.Element {
  const consoleWidth = useConsoleWidth();
  const branding = useBranding();
  const { features, openinfraUrl } = useSiteConfig();
  const t = useT();

  // Built as a list so a deployment that has no operating organization, docs
  // site or status page simply shows fewer entries — rendering an empty href
  // (or a stranded separator) is the failure mode this replaces.
  const entries: { key: string; node: JSX.Element }[] = [
    { key: 'copyright', node: <span>© {branding.appName}</span> },
  ];

  if (branding.orgName && branding.orgUrl) {
    entries.push({
      key: 'org',
      node: (
        <a
          href={branding.orgUrl}
          className="hover:text-crimson"
          target="_blank"
          rel="noopener noreferrer"
        >
          {branding.orgName}
        </a>
      ),
    });
  }

  if (branding.docsUrl) {
    entries.push({
      key: 'docs',
      node: (
        <a
          href={branding.docsUrl}
          className="hover:text-crimson"
          target="_blank"
          rel="noopener noreferrer"
        >
          {t('chrome.footer.docs', 'Docs')}
        </a>
      ),
    });
  }

  if (branding.statusUrl) {
    entries.push({
      key: 'status',
      node: (
        <a
          href={branding.statusUrl}
          className="hover:text-crimson"
          target="_blank"
          rel="noopener noreferrer"
        >
          {t('chrome.footer.status', 'Status')}
        </a>
      ),
    });
  }

  entries.push({
    key: 'terms',
    node: (
      <Link href="/terms" prefetch={false} className="hover:text-crimson">
        {t('chrome.footer.terms', 'Terms')}
      </Link>
    ),
  });

  if (features.publicStats) {
    entries.push({
      key: 'stats',
      node: (
        <Link href="/stats" prefetch={false} className="hover:text-crimson">
          {t('chrome.footer.stats', 'Stats')}
        </Link>
      ),
    });
  }

  if (features.openinfra) {
    const label = t('chrome.footer.openinfra', 'OpenInfra');
    entries.push({
      key: 'openinfra',
      // Another deployment's page when this one links there (openinfraUrl).
      node: openinfraUrl ? (
        <a
          href={openinfraUrl}
          className="hover:text-crimson"
          target="_blank"
          rel="noopener noreferrer"
        >
          {label}
        </a>
      ) : (
        <Link href="/openinfra" prefetch={false} className="hover:text-crimson">
          {label}
        </Link>
      ),
    });
  }

  if (branding.team.length > 0) {
    entries.push({
      key: 'team',
      node: (
        <Link href="/team" prefetch={false} className="hover:text-crimson">
          {t('chrome.footer.team', 'Team')}
        </Link>
      ),
    });
  }

  if (branding.githubUrl) {
    entries.push({
      key: 'github',
      node: (
        <a
          href={branding.githubUrl}
          className="hover:text-crimson"
          target="_blank"
          rel="noopener noreferrer"
        >
          GitHub
        </a>
      ),
    });
  }

  // Distribution links last, so the console's own entries keep their places.
  for (const link of branding.footerLinks) {
    entries.push({
      key: `footer:${link.url}`,
      node: (
        <a href={link.url} className="hover:text-crimson" target="_blank" rel="noopener noreferrer">
          {link.label}
        </a>
      ),
    });
  }

  if (hasBuildInfo()) entries.push({ key: 'build', node: <BuildInfo /> });

  return (
    <footer
      className={`mx-auto w-full ${consoleWidth} px-4 py-6 text-center text-sm text-gray-500 sm:px-6`}
    >
      <div className="flex flex-wrap items-center justify-center gap-x-4 gap-y-1.5 [&>a]:inline-flex [&>a]:min-h-8 [&>a]:items-center sm:gap-x-3 sm:gap-y-1">
        {entries.map((entry, index) => (
          <Fragment key={entry.key}>
            {index > 0 && (
              <span aria-hidden="true" className="hidden sm:inline">
                ·
              </span>
            )}
            {entry.key === 'build' ? (
              <div className="basis-full sm:basis-auto">{entry.node}</div>
            ) : (
              entry.node
            )}
          </Fragment>
        ))}
      </div>
    </footer>
  );
}
