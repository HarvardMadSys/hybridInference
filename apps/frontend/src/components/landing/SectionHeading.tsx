import type { ReactNode } from 'react';

interface SectionHeadingProps {
  /** Ties the section's `aria-labelledby` to the heading. */
  id: string;
  eyebrow: string;
  title: ReactNode;
  subtitle?: string;
}

/**
 * The landing page's section heading: a small uppercase label over a compact
 * sans-serif title, left-aligned. The hero keeps the serif display face, so
 * the sections under it read as one quieter system.
 */
export function SectionHeading({ id, eyebrow, title, subtitle }: SectionHeadingProps): JSX.Element {
  return (
    <div className="max-w-2xl">
      <p className="text-xs font-medium uppercase tracking-[0.14em] text-gray-500">{eyebrow}</p>
      <h2
        id={id}
        className="mt-2 text-2xl font-semibold tracking-tight text-gray-900 sm:text-[1.75rem]"
      >
        {title}
      </h2>
      {subtitle && <p className="mt-2 text-base leading-relaxed text-gray-600">{subtitle}</p>}
    </div>
  );
}

/** The card every landing grid uses: a hairline border on the page's surface. */
export const LANDING_CARD =
  'rounded-xl border border-gray-200 bg-white p-6 transition-colors duration-200 hover:border-crimson/30';

/** The tinted square an icon sits in, at the top of a card. */
export const LANDING_ICON_TILE =
  'inline-flex h-9 w-9 items-center justify-center rounded-lg bg-crimson/10 text-crimson';
