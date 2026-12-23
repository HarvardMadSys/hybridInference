'use client';

import { useLocale } from './LocaleProvider';
import { useBranding } from './SiteConfigProvider';

/** The deployment's data-policy notice in the reader's language, else as it was written. */
export function useDataPolicyNotice(): string {
  const { dataPolicyNotice, dataPolicyNoticeTranslations } = useBranding();
  return dataPolicyNoticeTranslations[useLocale()] ?? dataPolicyNotice;
}
