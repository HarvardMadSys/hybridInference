import type { ReactNode } from 'react';

interface SectionHeadingProps {
  /** Ties the section's `aria-labelledby` to the heading. */
  id: string;
  title: ReactNode;
  subtitle?: string;
}

/**
 * A section heading as /stats and /openinfra draw theirs: a serif title over
 * one line of grey description.
 */
export function SectionHeading({ id, title, subtitle }: SectionHeadingProps): JSX.Element {
  return (
    <div className="space-y-1">
      <h2 id={id} className="font-serif text-2xl font-semibold text-gray-900">
        {title}
      </h2>
      {subtitle && <p className="max-w-3xl text-sm text-gray-600">{subtitle}</p>}
    </div>
  );
}
