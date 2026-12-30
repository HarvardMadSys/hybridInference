'use client';

import { AuthProvider } from './AuthProvider';
import { ThemeProvider } from './ThemeProvider';
import { LocaleProvider } from './LocaleProvider';
import { LocaleAccountSync } from './LocaleAccountSync';
import { QueryProvider } from './QueryProvider';
import { ToastProvider } from './ToastProvider';
import { SiteConfigProvider } from './SiteConfigProvider';
import { TwoFactorProvider } from './TwoFactorProvider';
import { SetupGate } from '@/components/features/setup/SetupGate';
import type { RuntimeSiteConfig } from '@/config/site-config';
import { readCatalog } from '@/lib/i18n/catalogs';
import { SOURCE_LOCALE, type Locale } from '@/lib/i18n/locales';

export function Providers({
  children,
  initialSiteConfig,
  locale = SOURCE_LOCALE,
  moduleLocale = '',
}: {
  children: React.ReactNode;
  initialSiteConfig: RuntimeSiteConfig;
  /** The console's language for this request, resolved by the root layout. */
  locale?: Locale;
  /** The compiled-in module's server `locale`. */
  moduleLocale?: string;
}) {
  return (
    <ThemeProvider>
      <SiteConfigProvider initialConfig={initialSiteConfig}>
        <LocaleProvider locale={locale} catalog={readCatalog(locale)} moduleLocale={moduleLocale}>
          <QueryProvider>
            <AuthProvider>
              <LocaleAccountSync />
              {/* Above every route, including those a Site UI module renders, so
                a deployment without an administrator opens on /setup. */}
              <TwoFactorProvider>
                <SetupGate>{children}</SetupGate>
              </TwoFactorProvider>
              <ToastProvider />
            </AuthProvider>
          </QueryProvider>
        </LocaleProvider>
      </SiteConfigProvider>
    </ThemeProvider>
  );
}

export { useAuth } from './AuthProvider';
