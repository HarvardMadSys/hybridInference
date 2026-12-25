import { spawnSync } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { join, resolve } from 'node:path';
import { expect, it } from 'vitest';

import { ciReporterOptions } from './ciCaseReporter';

it('leaves Vitest defaults intact and only adds annotations on GitHub Actions', () => {
  expect(ciReporterOptions({ GITHUB_ACTIONS: 'true' })).toStrictEqual({});
  const env = { CI_VITEST_REPORT: 'report.json' };
  const reporter = expect.objectContaining({ onTestRunEnd: expect.any(Function) });
  expect(ciReporterOptions(env).reporters).toEqual(['default', reporter]);
  expect(ciReporterOptions({ ...env, GITHUB_ACTIONS: 'false' }).reporters).toEqual([
    'default',
    reporter,
  ]);
  expect(ciReporterOptions({ ...env, GITHUB_ACTIONS: 'true' }).reporters).toEqual([
    'default',
    'github-actions',
    reporter,
  ]);
});

// Run only these two fixtures with the installed Vitest: reporting locations
// and .each metadata are runner behavior, not assumptions made by a mock.
it(
  'keeps named cases across insertions without publishing runtime data',
  { timeout: 20000 },
  () => {
    const app = resolve(__dirname, '../..');
    const dir = mkdtempSync(join(app, '.ci-case-test-'));
    try {
      writeFileSync(
        join(dir, 'vitest.config.ts'),
        `import { ciReporterOptions } from '../src/test-utils/ciCaseReporter';
       export default { test: { name: 'node', include: ['*.case.ts'], ...ciReporterOptions(process.env) } };`,
      );
      const fixture = (extra = '') => `
      import { describe, it } from 'vitest';
      describe('accounts', () => {
        ${extra}
        it('reads', () => console.log('canary-stdout'));
        it('reads', () => { throw new Error('canary-error'); });
        it('reads #2', () => {});
        describe('expired', () => { it('reads', () => {}); });
        describe.each(['canary-tenant'])('tenant %s', () => {
          it.each([{ id: 'canary-one' }, { id: 'canary-two' }])('loads $id', () => {});
        });
        const value = 'canary-value';
        it(\`formats \${value}\`, () => {});
        it('Authorization: Bearer canary-literal', () => {});
      });`;
      writeFileSync(join(dir, 'before.case.ts'), fixture());
      writeFileSync(join(dir, 'after.case.ts'), fixture("it('unrelated', () => {});\n"));
      const result = spawnSync(
        process.execPath,
        [
          join(app, 'node_modules/vitest/vitest.mjs'),
          'run',
          '--maxWorkers=1',
          'before.case.ts',
          'after.case.ts',
        ],
        {
          cwd: dir,
          timeout: 15000,
          env: { ...process.env, CI_VITEST_REPORT: 'report.json', GITHUB_ACTIONS: 'false' },
        },
      );
      expect(result.status).toBe(1); // The second "reads" deliberately fails.
      const json = readFileSync(join(dir, 'report.json'), 'utf8');
      expect(json).not.toContain('canary');
      const { version, suite, cases } = JSON.parse(json);
      expect({ version, suite }).toEqual({ version: 1, suite: 'vitest' });
      const prefix = 'node::before.case.ts::';
      const ids = Object.keys(cases).filter((id) => id.startsWith(prefix));
      expect(ids).toHaveLength(8);
      expect(cases[`${prefix}accounts > reads`]).toEqual({
        outcome: 'passed',
        seconds: expect.any(Number),
      });
      expect(cases[`${prefix}accounts > reads #2`].outcome).toBe('failed');
      expect(cases[`${prefix}accounts > reads \\#2`].outcome).toBe('passed');
      expect(cases[`${prefix}accounts > expired > reads`].outcome).toBe('passed');
      expect(ids.filter((id) => /tenant %s \[\w+\] > loads \$id \[\w+\]$/.test(id))).toHaveLength(
        2,
      );
      expect(ids.some((id) => id.includes('formats {…}'))).toBe(true);
      for (const id of ids) {
        expect(cases[id.replace('before.case.ts', 'after.case.ts')]).toEqual({
          outcome: cases[id].outcome,
          seconds: expect.any(Number),
        });
      }
      expect(cases['node::after.case.ts::accounts > unrelated'].outcome).toBe('passed');
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  },
);
