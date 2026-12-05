'use client';

import { SITE_CONFIG_ERROR_DIGEST } from '@/config/site-config-error';

/**
 * The last page that can paint when the root layout, its styles or the site
 * configuration failed. It cannot import the app's CSS or React context, so it
 * carries a small palette of its own — and reads the saved appearance first so
 * a dark-mode visitor is not flashed a white page.
 */
const THEME_FALLBACK_SCRIPT = `(()=>{try{const v=localStorage.getItem('hybridinference-theme');const dark=v==='dark'||(v!=='light'&&typeof matchMedia==='function'&&matchMedia('(prefers-color-scheme: dark)').matches);const s=document.documentElement.style;s.setProperty('--ge-bg',dark?'#0b1220':'#f8fafc');s.setProperty('--ge-fg',dark?'#e5edf7':'#111827');s.setProperty('--ge-muted',dark?'#a9b8cc':'#4b5563');s.setProperty('--ge-btn-bg',dark?'#e5edf7':'#111827');s.setProperty('--ge-btn-fg',dark?'#0b1220':'#ffffff');s.setProperty('--ge-focus',dark?'#93c5fd':'#2563eb')}catch(e){}})()`;

export default function GlobalError({
  error,
}: {
  error: Error & { digest?: string };
  reset: () => void;
}) {
  const configurationFailed = error.digest === SITE_CONFIG_ERROR_DIGEST;
  const title = configurationFailed
    ? 'Site configuration could not be loaded'
    : 'Unable to load the site';

  return (
    <html lang="en">
      <head>
        <title>{title}</title>
        <style>{`.ge-retry:focus-visible{outline:2px solid var(--ge-focus,#2563eb);outline-offset:3px}`}</style>
      </head>
      <body
        style={{
          margin: 0,
          background: 'var(--ge-bg, #f8fafc)',
          color: 'var(--ge-fg, #111827)',
          fontFamily: 'system-ui, sans-serif',
        }}
      >
        <script dangerouslySetInnerHTML={{ __html: THEME_FALLBACK_SCRIPT }} />
        <main style={{ maxWidth: '32rem', margin: '15vh auto', padding: '2rem' }}>
          <h1 style={{ fontSize: '1.75rem', lineHeight: 1.25 }}>{title}</h1>
          <p style={{ color: 'var(--ge-muted, #4b5563)', lineHeight: 1.6 }}>
            {configurationFailed
              ? 'The site settings are temporarily unavailable. Please retry. If the problem continues, contact the site administrator.'
              : 'Please retry. If the problem continues, contact the site administrator.'}
          </p>
          {/* A full navigation also retries root-layout and metadata loading. */}
          <a
            href=""
            className="ge-retry"
            style={{
              display: 'inline-block',
              marginTop: '1rem',
              padding: '0.75rem 1.25rem',
              borderRadius: '0.5rem',
              background: 'var(--ge-btn-bg, #111827)',
              color: 'var(--ge-btn-fg, #fff)',
              textDecoration: 'none',
            }}
          >
            Retry
          </a>
        </main>
      </body>
    </html>
  );
}
