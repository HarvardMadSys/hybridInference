'use client';

import { useBranding } from '@/components/providers/SiteConfigProvider';
import { useT } from '@/components/providers/useT';

export function Sponsors(): JSX.Element | null {
  const { sponsors } = useBranding();
  const t = useT();
  if (sponsors.length === 0) {
    return null;
  }
  return (
    <section className="w-full py-10" aria-label={t('landing.sponsors.label', 'sponsors')}>
      <p className="text-center text-xs font-medium uppercase tracking-[0.14em] text-gray-500">
        {t('landing.sponsors.title', 'Sponsors')}
      </p>
      <div className="mt-6 flex flex-wrap items-center justify-center gap-x-10 gap-y-6 sm:gap-x-14">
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
