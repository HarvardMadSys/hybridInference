import { createHash } from 'node:crypto';
import { readFileSync, writeFileSync } from 'node:fs';
import type { Node } from 'typescript';
import type { TestCase, TestSuite } from 'vitest/node';
import type { Reporter } from 'vitest/reporters';

// Vitest expands .each/.for and JS interpolations before reporting. Only publish
// text from the declaration, never a runtime name (including parent suites).
function declaredTitles(ts: typeof import('typescript'), file: string) {
  const titles = new Map<string, string>();
  let text: string;
  try {
    text = readFileSync(file, 'utf8');
  } catch {
    return titles; // Virtual or unavailable source: use opaque identities.
  }
  const source = ts.createSourceFile(file, text, ts.ScriptTarget.Latest);
  function visit(node: Node) {
    if (ts.isCallExpression(node) && node.arguments.length) {
      const arg = node.arguments[0];
      const callee = node.expression;
      if (
        (ts.isStringLiteralLike(arg) || ts.isTemplateExpression(arg)) &&
        /^(?:it|test|describe|suite)\b/.test(callee.getText(source))
      ) {
        const title = ts.isStringLiteralLike(arg)
          ? arg.text
          : [arg.head.text, ...arg.templateSpans.map((span) => span.literal.text)].join('{…}');
        // Vitest 4 points at `it` for it(...), but the second `(` for it.each(...)(...).
        const position =
          ts.isCallExpression(callee) || ts.isTaggedTemplateExpression(callee)
            ? callee.end
            : callee.getStart(source);
        const { line, character } = source.getLineAndCharacterOfPosition(position);
        titles.set(`${line + 1}:${character + 1}`, title);
      }
    }
    ts.forEachChild(node, visit);
  }
  visit(source);
  return titles;
}

// Also withhold obvious credentials, URLs and email addresses in literal titles.
const SENSITIVE =
  /[\r\n]|:\/\/|\S+@\S+\.\S+|\b(?:basic|bearer)\s+\S+|(?:password|secret|token|key|authorization|cookie)\s*[:=]|\b(?:sk[-_]|gh[pousr]_|github_pat_|glpat-)[\w-]+|[\w-]{32,}/i;

function label(task: TestCase | TestSuite, titles: Map<string, string>) {
  const { location } = task;
  const title = location && titles.get(`${location.line}:${location.column}`);
  const safe = title && !SENSITIVE.test(title) ? title.replace(/([\\>#])/g, '\\$1') : null;
  if (safe && !task.options.each && title === task.name) return safe;
  const digest = createHash('sha256').update(task.name).digest('hex').slice(0, 16);
  return `${safe ?? (task.options.each ? 'each' : 'dynamic')} [${digest}]`;
}

export function caseReport(path: string): Reporter {
  return {
    async onTestRunEnd(modules) {
      const ts = await import('typescript');
      const cases: Record<string, { outcome: string; seconds: number | null }> = {};
      const counts = new Map<string, number>();
      // Collection order, not completion order. Only indistinguishable siblings
      // need an ordinal; unrelated insertions and line moves never enter the key.
      for (const mod of modules) {
        const titles = declaredTitles(ts, mod.moduleId);
        for (const test of mod.children.allTests()) {
          const names = [label(test, titles)];
          for (let parent = test.parent; parent.type === 'suite'; parent = parent.parent) {
            names.unshift(label(parent, titles));
          }
          const base = `${mod.project.name}::${mod.relativeModuleId}::${names.join(' > ')}`;
          const n = (counts.get(base) ?? 0) + 1;
          counts.set(base, n);
          const outcome = test.result().state;
          if (outcome === 'pending') continue;
          const ms = test.diagnostic()?.duration;
          cases[n === 1 ? base : `${base} #${n}`] = {
            outcome,
            seconds: ms === undefined ? null : ms / 1000,
          };
        }
      }
      try {
        writeFileSync(path, JSON.stringify({ version: 1, suite: 'vitest', cases }));
      } catch {
        console.warn('Unable to save CI case timings');
      }
    },
  };
}

export function ciReporterOptions(env: Record<string, string | undefined>) {
  if (!env.CI_VITEST_REPORT) return {};
  return {
    includeTaskLocation: true,
    reporters: [
      'default',
      ...(env.GITHUB_ACTIONS === 'true' ? ['github-actions'] : []),
      caseReport(env.CI_VITEST_REPORT),
    ],
  };
}
