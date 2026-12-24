'use client';

import { useMemo } from 'react';
import { fill } from '@/lib/utils/interpolate';
import { useLocale } from './LocaleProvider';
import { useSiteConfig } from './SiteConfigProvider';

/** Resolve the same text for the public page, account flows and dashboard.
 * Interpolate only display text, never the ids used to track acceptance.
 */
export function useConsentCopy() {
  const { features, consentTerms, branding } = useSiteConfig();
  const locale = useLocale();
  const source = features.researchConsent
    ? (consentTerms?.[locale] ?? consentTerms?.en)
    : undefined;
  const { appName, contactEmail } = branding;
  return useMemo(() => {
    if (!source) return undefined;
    const values = { app_name: appName, contact_email: contactEmail || '' };
    const format = (text: string) => fill(text, values);
    const screen = (page: typeof source.signup) => ({
      kicker: format(page.kicker),
      title: format(page.title),
      intro: format(page.intro),
      confirmations: page.confirmations,
      submit: format(page.submit),
    });
    return {
      header: format(source.header),
      overview: format(source.overview),
      data_use: source.data_use.map(format),
      signup: screen(source.signup),
      sign_in: { ...screen(source.sign_in), decline: format(source.sign_in.decline) },
      notice: format(source.notice),
      items: source.items.map((item) => ({
        id: item.id,
        title: format(item.title),
        label: format(item.label),
        body: item.body.map((block) => {
          if (Array.isArray(block)) return block.map(format);
          if (typeof block === 'string') return format(block);
          return format(contactEmail ? block.contact : block.fallback);
        }),
      })),
    };
  }, [source, appName, contactEmail]);
}

export type ResolvedConsentCopy = NonNullable<ReturnType<typeof useConsentCopy>>;
