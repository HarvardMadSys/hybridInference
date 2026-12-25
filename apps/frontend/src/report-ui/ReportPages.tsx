'use client';

import { notFound } from 'next/navigation';
import { useT } from '@/components/providers/useT';
import { useReports } from './useReports';

export function PortraitsPage() {
  const { portraits } = useReports();
  if (!portraits) return notFound();
  return <portraits.Page />;
}

export function PublicStatsPage() {
  const { PublicStats } = useReports();
  const t = useT();
  if (!PublicStats) {
    return <p>{t('stats.unavailable', 'Usage stats are not published for this site yet.')}</p>;
  }
  return <PublicStats />;
}
