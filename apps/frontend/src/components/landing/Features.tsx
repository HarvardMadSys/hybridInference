'use client';

import { useBranding } from '@/components/providers/SiteConfigProvider';
import { useT, type Translate } from '@/components/providers/useT';
import { LANDING_CARD, LANDING_ICON_TILE, SectionHeading } from './SectionHeading';

interface Feature {
  title: string;
  body: string;
  icon: JSX.Element;
}

const featureList = (t: Translate): Feature[] => [
  {
    title: t('landing.features.free_title', 'Free to use'),
    body: t(
      'landing.features.free_body',
      'No credit card required. Generous quota for research and prototyping.',
    ),
    icon: (
      <svg
        className="h-6 w-6"
        viewBox="0 0 24 24"
        fill="none"
        stroke="currentColor"
        strokeWidth={1.8}
        aria-hidden
      >
        <path
          strokeLinecap="round"
          strokeLinejoin="round"
          d="M9.813 15.904 9 18.75l-.813-2.846a4.5 4.5 0 0 0-3.09-3.09L2.25 12l2.846-.813a4.5 4.5 0 0 0 3.09-3.09L9 5.25l.813 2.846a4.5 4.5 0 0 0 3.09 3.09L15.75 12l-2.846.813a4.5 4.5 0 0 0-3.09 3.09ZM18.259 8.715 18 9.75l-.259-1.035a3.375 3.375 0 0 0-2.455-2.456L14.25 6l1.036-.259a3.375 3.375 0 0 0 2.455-2.456L18 2.25l.259 1.035a3.375 3.375 0 0 0 2.456 2.456L21.75 6l-1.035.259a3.375 3.375 0 0 0-2.456 2.456Z"
        />
      </svg>
    ),
  },
  {
    title: t('landing.features.dropin_title', 'Drop-in OpenAI replacement'),
    body: t(
      'landing.features.dropin_body',
      'Point your existing OpenAI client at our base_url. No code changes required.',
    ),
    icon: (
      <svg
        className="h-6 w-6"
        viewBox="0 0 24 24"
        fill="none"
        stroke="currentColor"
        strokeWidth={1.8}
        aria-hidden
      >
        <path
          strokeLinecap="round"
          strokeLinejoin="round"
          d="M7.5 21 3 16.5m0 0L7.5 12M3 16.5h13.5m0-13.5L21 7.5m0 0L16.5 12M21 7.5H7.5"
        />
      </svg>
    ),
  },
  {
    title: t('landing.features.models_title', 'Frontier models'),
    body: t(
      'landing.features.models_body',
      'Reach every model your deployment routes to behind a single unified API.',
    ),
    icon: (
      <svg
        className="h-6 w-6"
        viewBox="0 0 24 24"
        fill="none"
        stroke="currentColor"
        strokeWidth={1.8}
        aria-hidden
      >
        <path
          strokeLinecap="round"
          strokeLinejoin="round"
          d="M8.25 3v1.5M4.5 8.25H3m18 0h-1.5M4.5 12H3m18 0h-1.5m-15 3.75H3m18 0h-1.5M8.25 19.5V21M12 3v1.5m0 15V21m3.75-18v1.5m0 15V21m-9-1.5h10.5a2.25 2.25 0 0 0 2.25-2.25V6.75a2.25 2.25 0 0 0-2.25-2.25H6.75A2.25 2.25 0 0 0 4.5 6.75v10.5a2.25 2.25 0 0 0 2.25 2.25Zm.75-12h9v9h-9v-9Z"
        />
      </svg>
    ),
  },
];

export function Features(): JSX.Element {
  const branding = useBranding();
  const t = useT();
  return (
    <section className="w-full py-12 sm:py-16" aria-labelledby="landing-features">
      <SectionHeading
        id="landing-features"
        eyebrow={t('landing.features.eyebrow', 'Features')}
        title={
          <>
            {t('landing.features.why', 'Why')}{' '}
            <span className="text-crimson">{branding.siteHost}</span>
          </>
        }
        subtitle={t(
          'landing.features.subtitle',
          'Everything you need to build and ship LLM-powered applications.',
        )}
      />

      <div className="mt-10 grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
        {featureList(t).map((feature) => (
          <div key={feature.title} className={LANDING_CARD}>
            <span className={LANDING_ICON_TILE}>{feature.icon}</span>
            <h3 className="mt-4 text-base font-semibold text-gray-900">{feature.title}</h3>
            <p className="mt-1.5 text-sm leading-relaxed text-gray-600">{feature.body}</p>
          </div>
        ))}
      </div>
    </section>
  );
}
