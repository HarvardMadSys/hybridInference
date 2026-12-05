'use client';

import Link from 'next/link';

import { useT } from '@/components/providers/useT';

/**
 * A page that is not here.
 *
 * Drawn inside the console chrome, in the remaining main area, so the header's
 * way back and the footer stay on screen instead of below a full-height block.
 */
export default function NotFound(): JSX.Element {
  const t = useT();
  return (
    <section className="mx-auto w-full max-w-md py-12 text-center">
      <p className="text-sm font-semibold uppercase tracking-widest text-gray-500">404</p>
      <h1 className="mt-3 text-2xl font-semibold tracking-tight text-gray-900">
        {t('chrome.not_found.title', 'This page could not be found')}
      </h1>
      <p className="mt-3 text-sm leading-6 text-gray-600">
        {t(
          'chrome.not_found.body',
          'The page may have moved, or it may not be published on this site.',
        )}
      </p>
      <Link
        href="/"
        className="mt-6 inline-flex h-10 items-center justify-center rounded-md bg-gray-900 px-4 text-sm font-medium text-white transition-colors hover:bg-gray-800"
      >
        {t('chrome.not_found.home', 'Back to home')}
      </Link>
    </section>
  );
}
