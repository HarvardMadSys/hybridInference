'use client';

import Link from 'next/link';
import { useEffect, useState } from 'react';
import { useSiteConfig } from '@/components/providers/SiteConfigProvider';
import { useT } from '@/components/providers/useT';
import { getPublicStats, type PublicStats } from '@/lib/api/publicStats';
import { useFormatter } from '@/lib/i18n/useFormatter';
import { fill } from '@/lib/utils/interpolate';
import { LANDING_CARD_COMPACT, LANDING_TEXT_LINK } from './landingStyles';

/**
 * A strip of headline usage numbers under the hero, from the same public
 * snapshot as /stats. Shown only where the deployment publishes it; a missing
 * or failed snapshot leaves the strip out rather than showing zeros.
 */
export function UsageStats(): JSX.Element | null {
  const { features } = useSiteConfig();
  const [stats, setStats] = useState<PublicStats | null>(null);
  const t = useT();
  const fmt = useFormatter();

  useEffect(() => {
    if (!features.publicStats) return;
    let active = true;
    getPublicStats().then((res) => {
      if (active && res.status === 'ok') setStats(res.stats);
    });
    return () => {
      active = false;
    };
  }, [features.publicStats]);

  if (!features.publicStats || !stats) return null;

  // Everything recorded when the snapshot has it, as the /stats tiles do;
  // otherwise the window the snapshot covers.
  const allTime = stats.all_time;
  const tile = allTime ?? { ...stats.totals, countries: stats.countries };
  // "237 million" rather than "237M": the figures are the strip's whole point.
  const big = (n: number): string =>
    n >= 1_000_000
      ? fmt.number(n, { notation: 'compact', compactDisplay: 'long', maximumFractionDigits: 1 })
      : fmt.number(n);

  const items = [
    { value: big(tile.tokens), label: t('landing.usage.tokens', 'tokens served') },
    { value: big(tile.requests), label: t('landing.usage.requests', 'requests routed') },
    { value: big(tile.accounts), label: t('landing.usage.accounts', 'accounts') },
    {
      value: fmt.number(tile.countries.total),
      label: t('landing.usage.countries', 'countries & territories'),
    },
  ];

  const caption = allTime
    ? fill(t('landing.usage.since', 'Live from the gateway since {date}.'), {
        date: fmt.date(allTime.since, { month: 'long', year: 'numeric' }),
      })
    : fill(t('landing.usage.window', 'Live from the gateway over the last {days} days.'), {
        days: String(stats.window.days),
      });

  return (
    <section className="w-full pb-6" aria-label={t('landing.usage.label', 'usage')}>
      <dl className="grid grid-cols-2 gap-4 lg:grid-cols-4">
        {items.map((item) => (
          // The term comes first in a <dl>; the column is reversed so the
          // figure still reads above its label.
          <div key={item.label} className={`flex flex-col-reverse gap-1 ${LANDING_CARD_COMPACT}`}>
            <dt className="text-sm text-gray-500">{item.label}</dt>
            <dd className="font-serif text-[1.75rem] leading-tight text-gray-900">{item.value}</dd>
          </div>
        ))}
      </dl>
      <p className="mt-3 text-sm text-gray-500">
        {caption}{' '}
        <Link href="/stats" prefetch={false} className={LANDING_TEXT_LINK}>
          {t('landing.usage.more', 'See the usage stats')}
          <span aria-hidden> →</span>
        </Link>
      </p>
    </section>
  );
}
