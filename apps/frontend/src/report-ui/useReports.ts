'use client';

import { useSiteConfig } from '@/components/providers/SiteConfigProvider';
import { reports } from './active';

/** Both the console image and the gateway must supply each optional panel. */
export function useReports() {
  const { reportPanels, features } = useSiteConfig();
  return {
    insights: reportPanels?.usage_insights ? reports.insights : undefined,
    portraits: reportPanels?.user_portraits ? reports.portraits : undefined,
    portraitTitle: reportPanels?.user_portraits,
    automation: reportPanels?.automation_score ? reports.automation : undefined,
    DuplicateAccounts: reportPanels?.duplicate_accounts ? reports.DuplicateAccounts : undefined,
    PublicStats: features.publicStats ? reports.PublicStats : undefined,
  };
}
