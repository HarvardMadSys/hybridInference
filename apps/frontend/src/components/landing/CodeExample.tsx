'use client';

import { useState } from 'react';

import { useBranding } from '@/components/providers/SiteConfigProvider';
import { buildCurlExample } from './curlExample';
import { useT } from '@/components/providers/useT';
import { LANDING_SECTION, LANDING_SECTION_BODY } from './landingStyles';
import { SectionHeading } from './SectionHeading';

export function CodeExample(): JSX.Element | null {
  const [copied, setCopied] = useState(false);
  const branding = useBranding();
  const t = useT();

  if (!branding.exampleApiBase) {
    return null;
  }

  const curlExample = buildCurlExample(branding);

  async function handleCopy() {
    try {
      await navigator.clipboard.writeText(curlExample);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      // Clipboard API unavailable; do nothing.
    }
  }

  return (
    <section className={LANDING_SECTION} aria-labelledby="landing-quickstart">
      <SectionHeading
        id="landing-quickstart"
        eyebrow={t('landing.quickstart.eyebrow', 'Quickstart')}
        title={
          <>
            {t('landing.quickstart.title_lead', 'One')}{' '}
            <code className="font-mono text-[0.92em] text-crimson">curl</code>{' '}
            {t('landing.quickstart.title_tail', 'away')}
          </>
        }
        subtitle={t(
          'landing.quickstart.subtitle',
          'Use the same OpenAI client libraries you already know.',
        )}
      />

      <div
        className={`relative ${LANDING_SECTION_BODY} overflow-hidden rounded-xl border border-gray-800 bg-gray-900`}
      >
        <div className="flex items-center justify-between border-b border-white/10 px-4 py-2.5">
          <div className="flex items-center gap-3">
            <span className="flex items-center gap-1.5" aria-hidden>
              <span className="h-2.5 w-2.5 rounded-full bg-white/20" />
              <span className="h-2.5 w-2.5 rounded-full bg-white/20" />
              <span className="h-2.5 w-2.5 rounded-full bg-white/20" />
            </span>
            <span className="font-mono text-xs uppercase tracking-wider text-gray-400">bash</span>
          </div>
          <button
            type="button"
            onClick={handleCopy}
            className="rounded-md border border-white/15 px-3 py-1 text-xs font-medium text-gray-300 transition-colors duration-150 hover:bg-white/10 focus:outline-none focus-visible:ring-2 focus-visible:ring-white/40"
            aria-live="polite"
          >
            {copied
              ? t('landing.quickstart.copied', 'Copied!')
              : t('landing.quickstart.copy', 'Copy')}
          </button>
        </div>
        <pre className="overflow-x-auto px-5 py-5 text-sm leading-relaxed text-gray-100">
          <code>{curlExample}</code>
        </pre>
      </div>
    </section>
  );
}
