import { existsSync, readdirSync, readFileSync } from 'node:fs';
import { dirname, join, relative } from 'node:path';
import type { Metadata } from 'next';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { buildTimeSiteConfig } from '@/config/site-config';
import type { Locale } from '@/lib/i18n/locales';
import { catalogTranslator } from '@/lib/i18n/translate';

/**
 * Every console page has a tab title of its own, so that tabs, the browser
 * history and a screen reader's page announcement tell the pages apart.
 */

const reader = vi.hoisted(() => ({ locale: 'en' as Locale }));
vi.mock('@/lib/i18n/request.server', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/i18n/request.server')>();
  return {
    ...actual,
    requestTranslator: async () => catalogTranslator(actual.catalogFor(reader.locale)),
  };
});
vi.mock('@/config/site-config.server', () => ({
  loadRuntimeSiteConfig: async () => ({
    ...buildTimeSiteConfig,
    branding: { ...buildTimeSiteConfig.branding, appName: 'Site' },
  }),
}));

// These client views are imported beside `generateMetadata` in each page/layout
// file, pulling in React, Recharts, D3, PrismJS, and TanStack Query even though
// `generateMetadata` never touches them.
vi.mock('@/components/features/auth/ProtectedRoute', () => ({ ProtectedRoute: () => null }));
vi.mock('@/components/features/batches/BatchesView', () => ({ BatchesView: () => null }));
vi.mock('@/components/features/dashboard/DashboardView', () => ({ DashboardView: () => null }));
vi.mock('@/components/features/admin/geo/GeoGlobe', () => ({ GeoGlobe: () => null }));
vi.mock('@/app/dashboard/admin/AnalyticsTab', () => ({ AnalyticsTab: () => null }));
vi.mock('@/components/features/admin/AnnouncementsTab', () => ({ AnnouncementsTab: () => null }));
vi.mock('@/components/features/admin/LabMachinesTab', () => ({ LabMachinesTab: () => null }));
vi.mock('@/components/features/admin/BatchModelsTab', () => ({ BatchModelsTab: () => null }));
vi.mock('@/app/dashboard/admin/BatchesSectionNav', () => ({ BatchesSectionNav: () => null }));
vi.mock('@/components/features/admin/batchHealthContext', () => ({
  BatchHealthProvider: () => null,
  BatchProblemsBanner: () => null,
}));
vi.mock('@/app/dashboard/admin/ExperimentsTab', () => ({ ExperimentsTab: () => null }));
vi.mock('@/app/dashboard/admin/ExperimentResultsTab', () => ({ ExperimentResultsTab: () => null }));
vi.mock('@/components/features/admin/LogTab', () => ({ LogTab: () => null }));
vi.mock('@/components/features/admin/organizations/OrganizationsFeatureGate', () => ({
  OrganizationsFeatureGate: () => null,
}));
vi.mock('@/app/dashboard/admin/organizations/OrganizationsAdmin', () => ({
  OrganizationsAdmin: () => null,
}));
vi.mock('@/components/features/admin/RequestsTab', () => ({ RequestsTab: () => null }));
vi.mock('@/app/dashboard/admin/ModelsTab', () => ({ ModelsTab: () => null }));
vi.mock('@/components/features/admin/providerSelection', () => ({
  ProviderSelectionProvider: () => null,
}));
vi.mock('@/app/dashboard/admin/RoutingSectionNav', () => ({ RoutingSectionNav: () => null }));
vi.mock('@/components/features/admin/PerformanceTab', () => ({ PerformanceTab: () => null }));
vi.mock('@/components/features/admin/ProvidersTab', () => ({ ProvidersTab: () => null }));
vi.mock('@/app/dashboard/admin/SettingsTab', () => ({ SettingsTab: () => null }));
vi.mock('@/app/dashboard/admin/settingsLayout', () => ({ settingsTabKey: () => 'overview' }));
vi.mock('@/app/dashboard/admin/users', () => ({ default: () => null }));
vi.mock('@/components/features/admin/UserPortraitsTab', () => ({ UserPortraitsTab: () => null }));
vi.mock('@/components/features/organization/AuditLogView', () => ({ AuditLogView: () => null }));
vi.mock('@/components/features/organization/MembersView', () => ({ MembersView: () => null }));
vi.mock('@/components/features/organization/OverviewView', () => ({ OverviewView: () => null }));
vi.mock('@/components/features/organization/SettingsView', () => ({ SettingsView: () => null }));
vi.mock('@/components/features/organization/UsageView', () => ({ UsageView: () => null }));

const APP = join(__dirname, '..');

/** The page files under a directory of `app/`, but for those that only redirect. */
function pageFiles(dir: string): string[] {
  return readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const path = join(dir, entry.name);
    if (entry.isDirectory()) return pageFiles(path);
    if (entry.name !== 'page.tsx') return [];
    return /\b(redirect|permanentRedirect)\(/.test(readFileSync(path, 'utf8')) ? [] : [path];
  });
}

/** A page file's address: its directories, without the route groups. */
function route(page: string): string {
  const segments = relative(APP, dirname(page)).split('/');
  return `/${segments.filter((segment) => !segment.startsWith('(')).join('/')}`;
}

/** What Next titles a page with: the nearest `generateMetadata`, from the page outwards. */
async function title(page: string): Promise<Metadata['title']> {
  const files = [page];
  for (let dir = dirname(page); dir !== APP; dir = dirname(dir))
    files.push(join(dir, 'layout.tsx'));
  const file = files.find(
    (path) => existsSync(path) && /export \w+ generateMetadata\b/.test(readFileSync(path, 'utf8')),
  );
  if (!file) return undefined;
  const { generateMetadata } = (await import(/* @vite-ignore */ file)) as {
    generateMetadata: () => Promise<Metadata>;
  };
  return (await generateMetadata()).title;
}

async function titles(): Promise<Record<string, Metadata['title']>> {
  const found: Record<string, Metadata['title']> = {};
  for (const page of [...pageFiles(join(APP, 'dashboard')), ...pageFiles(join(APP, 'chat'))]) {
    found[route(page)] = await title(page);
  }
  return found;
}

afterEach(() => {
  reader.locale = 'en';
});

// The admin pages are imported whole, which takes longer than the default 5s
// on a loaded CI runner.
describe('console page titles', { timeout: 60_000 }, () => {
  it('name each page, then the area it is in, then the site', async () => {
    const found = await titles();

    // A new page belongs in this list, with a title no other page has.
    expect(found).toEqual({
      '/chat': 'Docs Assistant | Site',
      '/dashboard': 'Dashboard | Site',
      '/dashboard/batches': 'Batches | Site',
      '/dashboard/batches/[id]': 'Batch details | Site',
      '/dashboard/batches/new': 'Create a batch | Site',
      '/dashboard/keys': 'API Keys | Site',
      '/dashboard/keys/[prefix]': 'API key details | Site',
      '/dashboard/models': 'Models | Site',
      '/dashboard/playground': 'Chat | Site',
      '/dashboard/requests': 'Requests | Site',
      '/dashboard/settings': 'Settings | Site',
      '/dashboard/organization/audit-log': 'Audit log | Organization | Site',
      '/dashboard/organization/members': 'Members | Organization | Site',
      '/dashboard/organization/overview': 'Overview | Organization | Site',
      '/dashboard/organization/settings': 'Settings | Organization | Site',
      '/dashboard/organization/usage': 'Usage | Organization | Site',
      '/dashboard/admin/analytics': 'Analytics | Admin | Site',
      '/dashboard/admin/analytics/geo': 'Request origins | Analytics | Admin | Site',
      '/dashboard/admin/announcements': 'Announcements | Admin | Site',
      '/dashboard/admin/batches': 'Batches | Admin | Site',
      '/dashboard/admin/batches/lab': 'Lab machines | Batches | Admin | Site',
      '/dashboard/admin/batches/models': 'Models | Batches | Admin | Site',
      '/dashboard/admin/batches/requests': 'Request log | Batches | Admin | Site',
      '/dashboard/admin/experiments': 'Experiments | Admin | Site',
      '/dashboard/admin/experiments/results': 'Results | Experiments | Admin | Site',
      '/dashboard/admin/log': 'Log | Admin | Site',
      '/dashboard/admin/organizations': 'Organizations | Admin | Site',
      '/dashboard/admin/organizations/[id]/audit-log': 'Audit log | Organizations | Admin | Site',
      '/dashboard/admin/organizations/[id]/members': 'Members | Organizations | Admin | Site',
      '/dashboard/admin/organizations/[id]/overview': 'Overview | Organizations | Admin | Site',
      '/dashboard/admin/organizations/[id]/settings': 'Settings | Organizations | Admin | Site',
      '/dashboard/admin/organizations/[id]/usage': 'Usage | Organizations | Admin | Site',
      '/dashboard/admin/requests': 'Recent Requests | Admin | Site',
      '/dashboard/admin/routing': 'Routing | Admin | Site',
      '/dashboard/admin/routing/models': 'Models | Routing | Admin | Site',
      '/dashboard/admin/routing/performance': 'Performance | Routing | Admin | Site',
      '/dashboard/admin/routing/providers': 'Providers | Routing | Admin | Site',
      '/dashboard/admin/settings': 'Settings | Admin | Site',
      '/dashboard/admin/users': 'Users | Admin | Site',
      '/dashboard/admin/users/portraits': 'Portraits | Users | Admin | Site',
    });
    expect(new Set(Object.values(found)).size).toBe(Object.keys(found).length);
  });

  it('follow the reader’s language, except in the admin area', async () => {
    reader.locale = 'zh-CN';

    const found = await titles();

    expect(found['/dashboard/requests']).toBe('请求记录 | Site');
    expect(found['/dashboard/organization/members']).toBe('成员 | 机构 | Site');
    expect(found['/dashboard/admin/users']).toBe('Users | Admin | Site');
  });
});
