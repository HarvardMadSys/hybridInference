import { writeFileSync } from 'node:fs';
import type { Reporter } from 'vitest/reporters';

// Send only case identity, results and timings, never assertions, stdout or DOM snapshots.
export function caseReport(path: string): Reporter {
  const cases: Record<string, { outcome: string; seconds: number | null }> = {};
  return {
    onTestCaseResult(test) {
      const ms = test.diagnostic()?.duration;
      cases[`${test.module.relativeModuleId}::${test.id}`] = {
        outcome: test.result().state,
        seconds: ms === undefined ? null : ms / 1000,
      };
    },
    onTestRunEnd() {
      try {
        writeFileSync(path, JSON.stringify({ version: 1, suite: 'vitest', cases }));
      } catch {
        console.warn('Unable to save CI case timings');
      }
    },
  };
}
