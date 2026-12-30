import {
  copyFileSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  realpathSync,
  rmSync,
  writeFileSync,
} from 'node:fs';
import { createRequire } from 'node:module';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { runInNewContext } from 'node:vm';
import type { Metadata } from 'next';
import ts from 'typescript';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { buildTimeSiteConfig } from '@/config/site-config';
import type { Locale } from '@/lib/i18n/locales';
import { catalogTranslator } from '@/lib/i18n/translate';
import { META_MESSAGE_KEYS } from './contract';

/**
 * Page titles and descriptions: the module's server `metaMessages` word the
 * public routes, and nothing else.
 */

// There is no request here, so the reader's language is this one: English, the
// source, unless a test says otherwise.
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
    branding: { ...buildTimeSiteConfig.branding, appName: 'Runtime Console' },
  }),
}));

// Client views imported alongside `generateMetadata` on `/` and `/terms`;
// metadata tests never render them.
vi.mock('@/app/HomeContent', () => ({ HomeContent: () => null }));
vi.mock('@/site-ui/SiteUiBoundary', () => ({ TermsPageContent: () => null }));

type GenerateMetadata = () => Promise<Metadata>;

const PAGE_LOADERS = {
  '/': () => import('@/app/page'),
  '/login': () => import('@/app/login/layout'),
  '/signup': () => import('@/app/signup/layout'),
  '/forgot-password': () => import('@/app/forgot-password/layout'),
  '/reset-password': () => import('@/app/reset-password/layout'),
  '/verify-email': () => import('@/app/verify-email/layout'),
  '/terms': () => import('@/app/terms/page'),
  '/team': () => import('@/app/team/page'),
} satisfies Record<string, () => Promise<{ generateMetadata: GenerateMetadata }>>;

type PublicRoute = keyof typeof PAGE_LOADERS;
const ALL_ROUTES = Object.keys(PAGE_LOADERS) as PublicRoute[];

/**
 * Compile in a server entry exporting this wording, and read the requested
 * pages' metadata. One import at a time, after the reset: see `module.test.tsx`.
 */
async function metadataWith(
  metaMessages: unknown,
  locale = 'fr',
  routes: readonly PublicRoute[] = ALL_ROUTES,
) {
  vi.resetModules();
  vi.doMock('@site-ui/server', () => ({ locale, metaMessages }));
  const metadata: Record<string, Metadata> = {};
  for (const path of routes) {
    metadata[path] = await (await PAGE_LOADERS[path]()).generateMetadata();
  }
  return metadata;
}

afterEach(() => {
  vi.doUnmock('@site-ui/server');
  reader.locale = 'en';
});

describe('public page titles', { timeout: 60_000 }, () => {
  it('use the module’s wording on the routes it may word', async () => {
    const metadata = await metadataWith({
      'meta.home.title': '{app_name}, en français',
      'meta.home.description': 'La page d’accueil de {app_name}.',
      'meta.login.title': 'Connexion',
      'meta.signup.description': 'Créer un compte sur {app_name}.',
      'meta.forgot.title': 'Mot de passe oublié',
      'meta.reset.title': 'Nouveau mot de passe',
      'meta.verify.title': 'Vérification',
      'meta.terms.title': 'Conditions',
      'meta.terms.description': 'Les conditions de {app_name}.',
    });

    expect(metadata['/']).toEqual({
      title: 'Runtime Console, en français',
      description: 'La page d’accueil de Runtime Console.',
    });
    expect(metadata['/login']).toEqual({ title: 'Connexion | Runtime Console' });
    expect(metadata['/signup']).toEqual({
      title: 'Sign Up | Runtime Console',
      description: 'Créer un compte sur Runtime Console.',
    });
    expect(metadata['/forgot-password']).toEqual({
      title: 'Mot de passe oublié | Runtime Console',
    });
    expect(metadata['/reset-password']).toEqual({
      title: 'Nouveau mot de passe | Runtime Console',
    });
    expect(metadata['/verify-email']).toEqual({ title: 'Vérification | Runtime Console' });
    expect(metadata['/terms']).toEqual({
      title: 'Conditions | Runtime Console',
      description: 'Les conditions de Runtime Console.',
    });
  });

  it('leave a console route in English, whatever the module’s dictionary holds', async () => {
    const metadata = await metadataWith(
      {
        'meta.team.title': 'Équipe',
        'meta.team.description': 'Les personnes derrière {app_name}.',
        'team.eyebrow': 'Notre équipe',
        'chat.title': 'Discussion',
      },
      'fr',
      ['/team'],
    );

    expect(metadata['/team']).toEqual({
      title: 'Team | Runtime Console',
      description: 'The people building Runtime Console.',
    });
  });

  it('drop undeclared keys and values that are not text', async () => {
    const metadata = await metadataWith(
      {
        'meta.login.title': 42,
        'meta.signup.title': ['Inscription'],
        'meta.dashboard.title': 'Tableau de bord',
        toString: 'not a key',
      },
      'fr',
      ['/login', '/signup'],
    );

    expect(metadata['/login']).toEqual({ title: 'Log In | Runtime Console' });
    expect(metadata['/signup']).toEqual({ title: 'Sign Up | Runtime Console' });
  });

  it.each([
    ['declares no wording', undefined],
    ['words nothing', {}],
  ])('are the console’s when the module %s', async (_case, wording) => {
    const metadata = await metadataWith(wording);

    // The home page's title, and every description but the terms page's, are
    // the site's: the root layout's.
    expect(metadata).toEqual({
      '/': {},
      '/login': { title: 'Log In | Runtime Console' },
      '/signup': { title: 'Sign Up | Runtime Console' },
      '/forgot-password': { title: 'Forgot Password | Runtime Console' },
      '/reset-password': { title: 'Reset Password | Runtime Console' },
      '/verify-email': { title: 'Verify Email | Runtime Console' },
      '/terms': {
        title: 'Terms of Service | Runtime Console',
        description: 'Terms of Service for Runtime Console.',
      },
      '/team': expect.anything(),
    });
  });

  // Only the client half of a module knows whether it draws the account pages.
  // A landing-only module does not: they are the console's, in the reader's
  // language, whatever the module's own is.
  it.each(['', 'fr'])('the console words are the reader’s, not a module’s %j', async (l) => {
    reader.locale = 'zh-CN';
    expect((await metadataWith({}, l, ['/login']))['/login']).toEqual({
      title: '登录 | Runtime Console',
    });

    reader.locale = 'en';
    expect((await metadataWith({}, l, ['/login']))['/login']).toEqual({
      title: 'Log In | Runtime Console',
    });
  });

  it('are declared for exactly the pages that read them', () => {
    // A key no page reads is wording a module can supply and no tab will show.
    const read = new Set<string>();
    const visit = (dir: string) => {
      for (const entry of readdirSync(dir, { withFileTypes: true })) {
        const path = join(dir, entry.name);
        if (entry.isDirectory()) visit(path);
        else if (/\.tsx?$/.test(entry.name) && !/\.test\.tsx?$/.test(entry.name)) {
          for (const match of readFileSync(path, 'utf8').matchAll(
            /publicPageMetadata\('(\w+)'\)/g,
          )) {
            read.add(match[1]);
          }
        }
      }
    };
    visit(join(__dirname, '..', 'app'));

    const declared = new Set(META_MESSAGE_KEYS.map((key) => key.split('.')[1]));
    expect([...read].sort()).toEqual([...declared].sort());
  });
});

/**
 * The generated server bridge, built for a stand-in module in a directory of
 * its own, so nothing the rest of the suite reads is rewritten.
 */
describe('the server bridge', () => {
  const frontend = join(__dirname, '..', '..');
  const require_ = createRequire(import.meta.url);
  const resolve = require_(join(frontend, 'src', 'site-ui', 'resolve.js')) as {
    generateSiteUi: (dir: string, env: Record<string, string>) => unknown;
  };

  function bridgeFor(serverSource: string) {
    const root = mkdtempSync(join(tmpdir(), 'site-ui-bridge-'));
    const app = join(root, 'frontend');
    const moduleDir = join(root, 'module');
    mkdirSync(join(app, 'src', 'site-ui'), { recursive: true });
    mkdirSync(moduleDir);
    copyFileSync(join(frontend, 'tsconfig.json'), join(app, 'tsconfig.json'));
    // The bridge checks the entry against the contract, next to it.
    copyFileSync(
      join(frontend, 'src', 'site-ui', 'contract.ts'),
      join(app, 'src', 'site-ui', 'contract.ts'),
    );
    writeFileSync(
      join(moduleDir, 'client.tsx'),
      "export const descriptor = { siteUiApi: 1, id: 'bridge', locale: '' } as const;\n",
    );
    writeFileSync(join(moduleDir, 'server.ts'), serverSource);
    writeFileSync(join(moduleDir, 'styles.css'), '');
    resolve.generateSiteUi(app, { SITE_UI_DIR: moduleDir, SITE_UI_API: '1' });
    return { root, bridge: join(app, 'src', 'site-ui', 'active', 'server.ts') };
  }

  const baseConfig = ts.getParsedCommandLineOfConfigFile(
    join(frontend, 'tsconfig.json'),
    {},
    { ...ts.sys, onUnRecoverableConfigFileDiagnostic: () => undefined },
  );
  if (!baseConfig) throw new Error('tsconfig.json could not be read');
  const fixedOptions: ts.CompilerOptions = {
    ...baseConfig.options,
    noEmit: true,
    incremental: false,
  };
  const baseHost = ts.createCompilerHost(fixedOptions);
  const baseGetSourceFile = baseHost.getSourceFile.bind(baseHost);
  const baseFileExists = baseHost.fileExists.bind(baseHost);
  const baseReadFile = baseHost.readFile.bind(baseHost);
  const baseDirectoryExists = baseHost.directoryExists?.bind(baseHost);
  const sourceFileCache = new Map<string, ts.SourceFile | undefined>();
  const fileExistsCache = new Map<string, boolean>();
  const readFileCache = new Map<string, string | undefined>();
  const dirExistsCache = new Map<string, boolean>();
  const resolutionCache = ts.createModuleResolutionCache(
    frontend,
    (fileName) => fileName,
    fixedOptions,
  );
  let oldProgram: ts.Program | undefined;

  function typeErrors(bridge: string, scratchRoot: string): string[] {
    const realScratchRoot = realpathSync(scratchRoot);
    const isVolatile = (fileName: string) =>
      fileName.startsWith(scratchRoot) || fileName.startsWith(realScratchRoot);
    const host: ts.CompilerHost = {
      ...baseHost,
      fileExists(fileName) {
        if (isVolatile(fileName)) return baseFileExists(fileName);
        let exists = fileExistsCache.get(fileName);
        if (exists === undefined) {
          exists = baseFileExists(fileName);
          fileExistsCache.set(fileName, exists);
        }
        return exists;
      },
      readFile(fileName) {
        if (isVolatile(fileName)) return baseReadFile(fileName);
        if (!readFileCache.has(fileName)) {
          readFileCache.set(fileName, baseReadFile(fileName));
        }
        return readFileCache.get(fileName);
      },
      directoryExists: baseDirectoryExists
        ? (dirName) => {
            if (isVolatile(dirName)) return baseDirectoryExists(dirName);
            let exists = dirExistsCache.get(dirName);
            if (exists === undefined) {
              exists = baseDirectoryExists(dirName);
              dirExistsCache.set(dirName, exists);
            }
            return exists;
          }
        : undefined,
      getSourceFile(fileName, languageVersion, onError, shouldCreateNewSourceFile) {
        if (isVolatile(fileName)) {
          return baseGetSourceFile(fileName, languageVersion, onError, shouldCreateNewSourceFile);
        }
        const key = `${fileName}\0${typeof languageVersion === 'object' ? languageVersion.languageVersion : languageVersion}`;
        if (!sourceFileCache.has(key)) {
          sourceFileCache.set(
            key,
            baseGetSourceFile(fileName, languageVersion, onError, shouldCreateNewSourceFile),
          );
        }
        return sourceFileCache.get(key);
      },
      resolveModuleNameLiterals(moduleLiterals, containingFile, _redirectedReference, options) {
        return moduleLiterals.map((literal) =>
          ts.resolveModuleName(literal.text, containingFile, options, host, resolutionCache),
        );
      },
    };
    const program = ts.createProgram([bridge], fixedOptions, host, oldProgram);
    oldProgram = program;
    return ts
      .getPreEmitDiagnostics(program)
      .map((diagnostic) => ts.flattenDiagnosticMessageText(diagnostic.messageText, '\n'));
  }

  it('passes the module’s locale and wording through, and nothing else', () => {
    const { root, bridge } = bridgeFor('export {};\n');
    try {
      const { outputText } = ts.transpileModule(readFileSync(bridge, 'utf8'), {
        compilerOptions: { module: ts.ModuleKind.CommonJS },
      });
      const exports = {};
      const wording = { 'meta.terms.title': 'Conditions' };
      runInNewContext(outputText, {
        exports,
        require: () => ({ locale: 'fr', metaMessages: wording, internal: true }),
      });

      expect(exports).toEqual({ locale: 'fr', metaMessages: wording });
    } finally {
      rmSync(root, { recursive: true, force: true });
    }
  });

  it('fails the type check on wording that is not text', () => {
    const { root, bridge } = bridgeFor("export const metaMessages = { 'meta.terms.title': 42 };\n");
    try {
      const errors = typeErrors(bridge, root);

      expect(errors).toHaveLength(1);
      expect(errors[0]).toMatch(/is not assignable to type 'SiteUiServerModule/);
      expect(errors[0]).toMatch(/metaMessages\["meta\.terms\.title"\]/);
    } finally {
      rmSync(root, { recursive: true, force: true });
    }
  }, 60_000);

  it.each([
    ['an empty entry', 'export {};\n'],
    [
      'wording beside other exports',
      "export const locale = 'fr';\n" +
        "export const metaMessages = { 'meta.terms.title': 'Conditions' };\n" +
        'export const internal = true;\n',
    ],
  ])(
    'type-checks %s',
    (_case, source) => {
      const { root, bridge } = bridgeFor(source);
      try {
        expect(typeErrors(bridge, root)).toEqual([]);
      } finally {
        rmSync(root, { recursive: true, force: true });
      }
    },
    60_000,
  );
});
