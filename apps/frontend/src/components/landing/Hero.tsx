'use client';

import Link from 'next/link';
import { useAuth } from '@/components/providers';
import { useSiteConfig } from '@/components/providers/SiteConfigProvider';
import { useT, type Translate } from '@/components/providers/useT';
import { HeroArt } from './HeroArt';

function trustPoints(t: Translate): string[] {
  return [
    t('landing.hero.trust_no_card', 'No credit card required'),
    t('landing.hero.trust_compatible', 'OpenAI & Anthropic compatible'),
    t('landing.hero.trust_models', 'Frontier open models'),
  ];
}

export function Hero(): JSX.Element {
  const { branding, features } = useSiteConfig();
  const { state: auth } = useAuth();
  const t = useT();
  return (
    <section className="relative isolate w-full pb-10 pt-6 sm:pb-14 sm:pt-10">
      {/* The grid reaches out over main's side padding. */}
      <div
        aria-hidden
        className="landing-grid pointer-events-none absolute -inset-x-4 top-0 bottom-0 -z-10 sm:-inset-x-6"
      />

      <div className="grid items-center gap-10 lg:grid-cols-[minmax(0,1.05fr)_minmax(0,1fr)] lg:gap-8">
        <div className="animate-fade-in-up">
          {branding.orgTagline && branding.orgUrl && (
            <a
              href={branding.orgUrl}
              target="_blank"
              rel="noopener noreferrer"
              className="text-sm font-semibold uppercase tracking-widest text-crimson transition-colors duration-200 hover:text-crimson-dark"
            >
              {branding.orgTagline}
            </a>
          )}

          <h1 className="mt-3 font-serif text-4xl font-bold leading-tight tracking-tight text-gray-900 sm:text-5xl">
            {/* The name on its own line, so the tagline under it wraps at its
                spaces and never inside "open-source". */}
            <span className="block">{branding.appName}</span>{' '}
            {/* `break-keep`: wrap Chinese at its punctuation, not inside a word. */}
            <span className="break-keep text-crimson">
              {t('landing.hero.tagline', 'for open-source, research and education')}
            </span>
          </h1>

          <p className="mt-6 max-w-xl text-lg leading-relaxed text-gray-600">
            {t(
              'landing.hero.subtitle',
              'An OpenAI-compatible API powered by frontier open models — free for the research community.',
            )}
          </p>

          <div className="mt-8 flex flex-wrap items-center gap-3">
            {auth.isAuthenticated ? (
              <Link
                href="/dashboard"
                className="inline-flex h-11 items-center justify-center rounded-lg bg-crimson px-5 text-sm font-medium text-white shadow-subtle transition-colors duration-200 hover:bg-crimson-dark focus:outline-none focus-visible:ring-2 focus-visible:ring-crimson focus-visible:ring-offset-2"
              >
                {t('chrome.header.dashboard', 'Dashboard')}
              </Link>
            ) : (
              <>
                {features.publicSignup && (
                  <Link
                    href="/signup"
                    className="group inline-flex h-11 items-center justify-center gap-2 rounded-lg bg-crimson px-5 text-sm font-medium text-white shadow-subtle transition-colors duration-200 hover:bg-crimson-dark focus:outline-none focus-visible:ring-2 focus-visible:ring-crimson focus-visible:ring-offset-2"
                  >
                    {t('landing.hero.signup', 'Sign up free')}
                    <svg
                      className="h-4 w-4 transition-transform duration-200 group-hover:translate-x-0.5"
                      viewBox="0 0 20 20"
                      fill="currentColor"
                      aria-hidden
                    >
                      <path
                        fillRule="evenodd"
                        d="M3 10a.75.75 0 0 1 .75-.75h8.69L9.22 6.03a.75.75 0 1 1 1.06-1.06l4.5 4.5a.75.75 0 0 1 0 1.06l-4.5 4.5a.75.75 0 1 1-1.06-1.06l3.22-3.22H3.75A.75.75 0 0 1 3 10Z"
                        clipRule="evenodd"
                      />
                    </svg>
                  </Link>
                )}
                <Link
                  href="/login"
                  className="inline-flex h-11 items-center justify-center rounded-lg border border-gray-300 bg-white px-5 text-sm font-medium text-gray-900 transition-colors duration-200 hover:bg-gray-50 focus:outline-none focus-visible:ring-2 focus-visible:ring-gray-400 focus-visible:ring-offset-2"
                >
                  {t('landing.hero.signin', 'Sign in')}
                </Link>
              </>
            )}
          </div>

          <ul className="mt-8 flex flex-wrap items-center gap-x-5 gap-y-2 text-sm text-gray-500">
            {trustPoints(t).map((point) => (
              <li key={point} className="inline-flex items-center gap-1.5">
                <svg
                  className="h-4 w-4 text-crimson"
                  viewBox="0 0 20 20"
                  fill="currentColor"
                  aria-hidden
                >
                  <path
                    fillRule="evenodd"
                    d="M16.704 5.29a1 1 0 0 1 .006 1.414l-7.25 7.36a1 1 0 0 1-1.424.006l-3.75-3.75a1 1 0 1 1 1.414-1.414l3.038 3.038 6.546-6.648a1 1 0 0 1 1.414-.006Z"
                    clipRule="evenodd"
                  />
                </svg>
                {point}
              </li>
            ))}
          </ul>
        </div>

        <HeroArt className="mx-auto hidden max-w-lg sm:block lg:max-w-none" />
      </div>
    </section>
  );
}
