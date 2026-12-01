'use client';

import { useBranding } from '@/components/providers/SiteConfigProvider';
import { useT } from '@/components/providers/useT';
import { LANDING_SECTION } from './landingStyles';

export function Sponsors(): JSX.Element | null {
  const { sponsors } = useBranding();
  const t = useT();
  if (sponsors.length === 0) {
    return null;
  }
  return (
    <section className={LANDING_SECTION} aria-label={t('landing.sponsors.label', 'sponsors')}>
      <h2 className="font-serif text-2xl font-semibold text-gray-900">
        {t('landing.sponsors.title', 'Sponsors')}
      </h2>
      <div className="mt-4 flex flex-wrap items-center gap-x-10 gap-y-6 sm:gap-x-14">
        {sponsors.map((sponsor) => (
          // Runtime assets cannot use next/image because the neutral image
          // has no build-time knowledge of their origin.
          // eslint-disable-next-line @next/next/no-img-element
          <img
            key={sponsor.name}
            src={sponsor.src}
            alt={sponsor.alt}
            width={sponsor.width}
            height={sponsor.height}
            className={`${sponsor.className} w-auto`}
          />
        ))}
      </div>
    </section>
  );
}
