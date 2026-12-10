'use client';

import React from 'react';
import { config } from '@/config/env';
import { useBranding } from '@/components/providers/SiteConfigProvider';

// US Eastern time, labelled EST or EDT by the date itself. The zone is named
// explicitly, so the server render and the browser print the same text.
const EASTERN = new Intl.DateTimeFormat('en-US', {
  timeZone: 'America/New_York',
  year: 'numeric',
  month: '2-digit',
  day: '2-digit',
  hour: '2-digit',
  minute: '2-digit',
  hourCycle: 'h23',
  timeZoneName: 'short',
});

function formatTimestamp(iso: string): string {
  const parts: Record<string, string> = {};
  for (const { type, value } of EASTERN.formatToParts(new Date(iso))) {
    parts[type] = value;
  }
  return `${parts.year}-${parts.month}-${parts.day} ${parts.hour}:${parts.minute} ${parts.timeZoneName}`;
}

/** Whether this build has any identity worth the footer row. */
export function hasBuildInfo(): boolean {
  return Boolean(config.buildSha || config.buildTimestamp);
}

export function BuildInfo(): JSX.Element | null {
  const { buildSha, buildTimestamp } = config;
  const { commitUrlBase } = useBranding();
  // A local checkout has neither, and "build dev · local build" is a
  // developer-facing line with no action; leave it out of public footers.
  if (!buildSha && !buildTimestamp) return null;

  const shaPart =
    buildSha && commitUrlBase ? (
      <>
        build{' '}
        <a
          href={`${commitUrlBase}/${buildSha}`}
          target="_blank"
          rel="noreferrer"
          className="hover:underline"
        >
          {buildSha.slice(0, 7)}
        </a>
      </>
    ) : buildSha ? (
      <>build {buildSha.slice(0, 7)}</>
    ) : (
      <>build dev</>
    );

  const timePart = buildTimestamp ? (
    <time dateTime={buildTimestamp}>deployed {formatTimestamp(buildTimestamp)}</time>
  ) : (
    <>local build</>
  );

  return (
    <span>
      {shaPart} · {timePart}
    </span>
  );
}
