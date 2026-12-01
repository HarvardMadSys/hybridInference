'use client';

import Link from 'next/link';
import { useEffect, useState } from 'react';
import { useStatsFormat } from '@/app/stats/useStatsFormat';
import { useSiteConfig } from '@/components/providers/SiteConfigProvider';
import { useT } from '@/components/providers/useT';
import { getPublicStats, type PublicStats } from '@/lib/api/publicStats';
import { fill } from '@/lib/utils/interpolate';
import { LANDING_CARD_COMPACT, LANDING_TEXT_LINK } from './landingStyles';

/**
 * The headline tiles of /stats, under the hero: the same snapshot, labels,
 * notes and number format as that page, so a figure reads the same in both
 * places. Shown only where the deployment publishes it; a missing or failed
 * snapshot leaves the strip out rather than showing zeros.
 */
export function UsageStats(): JSX.Element | null {
  const { features } = useSiteConfig();
  const [stats, setStats] = useState<PublicStats | null>(null);
  const t = useT();
  const f = useStatsFormat();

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
  const tile = allTime ?? {
    ...stats.totals,
    countries: stats.countries,
    agents: stats.agents,
  };

  const tiles = [
    {
      label: t('stats.tile.tokens', 'Tokens served'),
      value: f.compact(tile.tokens),
      note: fill(t('stats.tile.tokens_note', '{requests} requests from {accounts} accounts'), {
        requests: f.compact(tile.requests),
        accounts: f.whole(tile.accounts),
      }),
    },
    {
      label: t('stats.tile.countries', 'Countries & territories'),
      value: f.whole(tile.countries.total),
      note: fill(
        t('stats.tile.countries_note', '{count} with {min}+ requests, on {continents} continents'),
        {
          count: String(tile.countries.total_min_requests),
          min: String(stats.thresholds.min_country_requests),
          continents: String(tile.countries.continents),
        },
      ),
    },
    {
      label: t('stats.tile.agents', 'Agent clients'),
      value: f.whole(tile.agents.clients_total),
      note: fill(
        t(
          'stats.tile.agents_note',
          '{multi} used by more than one account; {products} known agent products',
        ),
        {
          multi: String(tile.agents.clients_multi_account),
          products: String(tile.agents.products_total),
        },
      ),
    },
  ];

  const caption = allTime
    ? fill(t('landing.usage.since', 'Live from the gateway since {date}.'), {
        date: f.date(allTime.since),
      })
    : fill(t('landing.usage.window', 'Live from the gateway over the last {days} days.'), {
        days: String(stats.window.days),
      });

  return (
    <section className="w-full space-y-3 pb-6" aria-label={t('landing.usage.label', 'usage')}>
      <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
        {tiles.map((item) => (
          <div key={item.label} className={LANDING_CARD_COMPACT}>
            <p className="text-sm font-medium text-gray-600">{item.label}</p>
            <p className="mt-1 text-4xl font-semibold tracking-tight text-gray-950">{item.value}</p>
            <p className="mt-2 text-sm text-gray-600">{item.note}</p>
          </div>
        ))}
      </div>
      <p className="text-sm text-gray-500">
        {caption}{' '}
        <Link href="/stats" prefetch={false} className={LANDING_TEXT_LINK}>
          {t('landing.usage.more', 'See the usage stats')}
          <span aria-hidden> →</span>
        </Link>
      </p>
    </section>
  );
}
