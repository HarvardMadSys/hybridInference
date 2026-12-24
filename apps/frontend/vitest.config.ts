import { configDefaults, defineConfig } from 'vitest/config';
import { readdirSync, readFileSync } from 'node:fs';
import { join, relative, resolve } from 'node:path';
import { createRequire } from 'node:module';
import { caseReport } from './scripts/ci-case-reporter';

// The generated stub is written by the same resolver the Next config calls, so
// tests exercise the *resolved* module rather than a second, hand-maintained
// alias. Without this, a distribution build's `npm run test` would assert
// against the neutral UI while the build compiled in the distribution's — the
// exact disagreement the resolver exists to prevent.
const require_ = createRequire(import.meta.url);
const { prepareSiteUi, vitestAlias } = require_('./src/site-ui/resolve.js') as {
  prepareSiteUi: (dir: string) => unknown;
  vitestAlias: (dir: string, resolution: unknown) => Record<string, string>;
};

const frontendDir = __dirname;
const siteUi = prepareSiteUi(frontendDir);

// Pure mock-free `.test.ts` files under `src/` (excluding `src/site-ui/`,
// which exercises module resolution and filesystem bridges) can safely share a
// Node worker context (`isolate: false`). Any file that introduces mocks,
// spies, timers, global/env mutations, or a custom environment pragma
// automatically runs in the isolated `node` project instead.
const ISOLATION_REQUIRED =
  /\b(?:vi\.(?:mock|doMock|resetModules|stubGlobal|stubEnv|spyOn|useFakeTimers)|process\.env|Object\.defineProperty|setAccessToken)\b|@vitest-environment/;

function collectPureNodeTests(dir: string, acc: string[] = []): string[] {
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = join(dir, entry.name);
    if (entry.isDirectory()) {
      if (entry.name === 'node_modules' || full === join(frontendDir, 'src', 'site-ui')) continue;
      collectPureNodeTests(full, acc);
    } else if (entry.name.endsWith('.test.ts')) {
      const content = readFileSync(full, 'utf8');
      if (!ISOLATION_REQUIRED.test(content)) {
        acc.push(relative(frontendDir, full).replace(/\\/g, '/'));
      }
    }
  }
  return acc;
}

const pureNodeTests = collectPureNodeTests(join(frontendDir, 'src'));

export default defineConfig({
  test: {
    setupFiles: ['./vitest.setup.ts'],
    projects: [
      {
        extends: true,
        test: {
          name: 'dom',
          environment: 'happy-dom',
          environmentOptions: {
            happyDOM: {
              settings: {
                navigation: {
                  disableMainFrameNavigation: true,
                  disableFallbackToSetURL: true,
                },
              },
            },
          },
          include: ['**/*.test.tsx'],
          exclude: [...configDefaults.exclude],
        },
      },
      {
        extends: true,
        test: {
          name: 'node-pure',
          environment: 'node',
          isolate: false,
          include: pureNodeTests,
          exclude: [...configDefaults.exclude],
        },
      },
      {
        extends: true,
        test: {
          name: 'node',
          environment: 'node',
          include: ['**/*.test.ts'],
          exclude: [...configDefaults.exclude, ...pureNodeTests],
        },
      },
    ],
    ...(process.env.CI_VITEST_REPORT
      ? { reporters: ['default', 'github-actions', caseReport(process.env.CI_VITEST_REPORT)] }
      : {}),
  },
  resolve: {
    alias: {
      '@': resolve(frontendDir, 'src'),
      ...vitestAlias(frontendDir, siteUi),
    },
  },
  oxc: {
    jsx: { runtime: 'automatic' },
  },
});
