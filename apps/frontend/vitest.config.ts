import { configDefaults, defineConfig } from 'vitest/config';
import { readdirSync, readFileSync } from 'node:fs';
import { availableParallelism } from 'node:os';
import { join, relative, resolve } from 'node:path';
import { createRequire } from 'node:module';
import { ciReporterOptions } from './src/test-utils/ciCaseReporter';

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

// Pure mock-free test files under `src/` (excluding `src/site-ui/`, which
// exercises module resolution and filesystem bridges) can safely share a
// worker context (`isolate: false`). Any file that introduces mocks, spies,
// timers, global/env mutations, or a custom environment pragma automatically
// runs in an isolated project instead.
const ISOLATION_REQUIRED =
  /\b(?:vi\.(?:mock|doMock|resetModules|stubGlobal|stubEnv|spyOn|useFakeTimers)|process\.env|Object\.defineProperty|setAccessToken)\b|@vitest-environment/;

function collectPureTests(
  dir: string,
  suffix: '.test.ts' | '.test.tsx',
  acc: string[] = [],
): string[] {
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = join(dir, entry.name);
    if (entry.isDirectory()) {
      if (entry.name === 'node_modules' || full === join(frontendDir, 'src', 'site-ui')) continue;
      collectPureTests(full, suffix, acc);
    } else if (entry.name.endsWith(suffix)) {
      const content = readFileSync(full, 'utf8');
      if (!ISOLATION_REQUIRED.test(content)) {
        acc.push(relative(frontendDir, full).replace(/\\/g, '/'));
      }
    }
  }
  return acc;
}

const pureNodeTests = collectPureTests(join(frontendDir, 'src'), '.test.ts');
const pureDomTests = collectPureTests(join(frontendDir, 'src'), '.test.tsx');

// jsdom tests that stub non-configurable `window.location` cannot redefine it
// inside a Node VM context (vmThreads/vmForks) and run in the `forks` pool.
const DOM_FORKS_TESTS = ['src/components/analytics/PublicAnalytics.test.tsx'];

const happyDomOptions = {
  happyDOM: {
    settings: {
      navigation: {
        disableMainFrameNavigation: true,
        disableFallbackToSetURL: true,
      },
    },
  },
};

// Vitest 4 internally clears `isolate` for `vmForks`/`vmThreads` so workers are
// reused across files; when it starts a single worker, Vitest's `groupSpecs`
// batches all files into a single VM context and leaks `vi.mock` registrations
// across files. Fall back to `forks` in single-worker runs.
function isSingleWorkerRun(): boolean {
  const argv = process.argv;
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (
      arg === '--maxWorkers=1' ||
      arg === '--max-workers=1' ||
      arg === '--no-file-parallelism' ||
      arg === '--fileParallelism=false' ||
      arg === '--file-parallelism=false'
    ) {
      return true;
    }
    if ((arg === '--maxWorkers' || arg === '--max-workers') && argv[i + 1] === '1') return true;
  }
  // By default there is one worker less than processors, and in watch mode half as many.
  return availableParallelism() <= 3;
}

const domPool = isSingleWorkerRun() ? 'forks' : 'vmForks';

export default defineConfig({
  test: {
    setupFiles: ['./vitest.setup.ts'],
    // A wait fails where a test asked for it, not in the wrapper of every wait.
    onStackTrace: (_error, { file }) => !file.endsWith('/src/test-utils/waitsIncludeEffects.ts'),
    vmMemoryLimit: '768MB',
    projects: [
      {
        extends: true,
        test: {
          name: 'dom-pure',
          pool: 'forks',
          environment: 'happy-dom',
          environmentOptions: happyDomOptions,
          isolate: false,
          include: pureDomTests,
          exclude: [...configDefaults.exclude, ...DOM_FORKS_TESTS],
        },
      },
      {
        extends: true,
        test: {
          name: 'dom',
          pool: domPool,
          environment: 'happy-dom',
          environmentOptions: happyDomOptions,
          include: ['**/*.test.tsx'],
          exclude: [...configDefaults.exclude, ...DOM_FORKS_TESTS, ...pureDomTests],
        },
      },
      {
        extends: true,
        test: {
          name: 'dom-forks',
          pool: 'forks',
          environment: 'jsdom',
          include: DOM_FORKS_TESTS,
          exclude: [...configDefaults.exclude],
        },
      },
      {
        extends: true,
        test: {
          name: 'node-pure',
          pool: 'forks',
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
          pool: 'forks',
          environment: 'node',
          include: ['**/*.test.ts'],
          exclude: [...configDefaults.exclude, ...pureNodeTests],
        },
      },
    ],
    ...ciReporterOptions(process.env),
  },
  resolve: {
    alias: {
      '@': resolve(frontendDir, 'src'),
      ...vitestAlias(frontendDir, siteUi),
    },
  },
  css: {
    postcss: {
      plugins: [],
    },
  },
  oxc: {
    jsx: { runtime: 'automatic' },
  },
});
