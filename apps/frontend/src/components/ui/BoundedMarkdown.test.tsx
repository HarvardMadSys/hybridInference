import '@testing-library/jest-dom/vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { UsageInsightsReport } from '@/components/features/admin/UsageInsightsReport';
import { UserPortraitCard } from '@/components/features/admin/UserPortraitCard';

import { Markdown } from './Markdown';
import { costsTooMuch } from './markdownCost';
import { nestsTooDeep } from './markdownNesting';

const broken = vi.hoisted(() => ({ text: null as string | null }));
vi.mock('react-markdown', async (importOriginal) => {
  const original = await importOriginal<typeof import('react-markdown')>();
  return {
    ...original,
    default: (props: Parameters<typeof original.default>[0]) => {
      if (broken.text !== null && props.children?.includes(broken.text)) throw new RangeError();
      return original.default(props);
    },
  };
});

vi.mock('./markdownCost', { spy: true });

const steps = (depth: number, indent: string) =>
  Array.from({ length: depth }, (_, level) => `${indent.repeat(level)}- step`).join('\n');

const DEEP: Record<string, string> = {
  'bullets on one line': `${'- '.repeat(60)}x`,
  'numbers on one line': `${'1. '.repeat(60)}x`,
  'quote marks on one line': `${'>'.repeat(600)} x`,
  'quote marks before a line across the page': `${'>'.repeat(600)} ---`,
  'lists indented line by line': steps(60, '  '),
  'lists that go on after a line across the page': `${steps(40, '  ')}\n${`${'- '.repeat(60)}\n${steps(40, '  ')}`.replace(/^/gm, ' '.repeat(80))}`,
  'lists indented with tabs': steps(60, '\t'),
  'nested emphasis': `${'*a **b '.repeat(30)}c${' d** e*'.repeat(30)}`,
  'nested images': `${'!['.repeat(60)}x${'](u)'.repeat(60)}`,
  'footnotes inside one another': '[^a]: b\n    '.repeat(60),
};

const COSTLY: Record<string, string> = {
  'a wide table of short rows': `${'|a'.repeat(100)}\n${'|-'.repeat(100)}\n${'|\n'.repeat(100)}`,
  'a long row under a short header': `|a|\n|-|\n${'|b'.repeat(10_000)}`,
  'full stops after an address': `https://a.example/${'.'.repeat(7200)}x`,
  'brackets that close nothing': 'a]'.repeat(5100),
  'words after a bracket that nothing closes': `[${'a '.repeat(7200)}`,
  'a quote that goes on without its mark': `> a\n${'a\n'.repeat(5000)}`,
  'paragraphs of a word': 'a\n\n'.repeat(10_100),
  'many lists on each line': `${'- '.repeat(40)}a\n`.repeat(260),
  'lines that are drawn as rules': `${'***\n'.repeat(100)}\n`.repeat(101),
  'words that indented quote marks do not part': `[${`${'a '.repeat(300)}\n    >\n`.repeat(25)}`,
  'rows under a single mark, which is no table': `|\n|-|\n${`|${'a] '.repeat(120)}\n`.repeat(30)}`,
  'a table with a line of equals signs': `|a|b|\n|-|-|\n===\n${'|c|d|\n'.repeat(3500)}`,
  'a table where a definition has its title': `[a]: b "\n|a|b|\n|-|-|\n${'|c|d|\n'.repeat(3500)}"`,
};

const REALISTIC: Record<string, string> = {
  'a long flat list': '- item\n'.repeat(5000),
  'a list as deep as they get': steps(12, '    '),
  'a line across the page': `${'- '.repeat(120)}-\n> quoted\n\n${'* '.repeat(120)}\n`,
  'a line of tildes': '~'.repeat(100_000),
  'a drawn separator': `\`\`\`\n${'>'.repeat(200)}\n${'*'.repeat(200)}\n\`\`\``,
  'many marks in one paragraph': 'a **b** _c_ [d](u) ~~e~~ snake_case_name '.repeat(250),
  'marks without another half': 'char *name;\nint *_count[\n'.repeat(500),
  'brackets across the paragraphs of a Windows file': `${'see [a\r\n\r\n'.repeat(60)}${'b] c\r\n\r\n'.repeat(60)}`,
  'a table of 1,500 rows': `| Name | Size | Note |\n|---|---|---|\n${'| a_b.c | 12 | - |\n'.repeat(1500)}`,
  'a table of links': `| Name | Status |\n|---|---|\n${'| [a_b](https://a.example/a "A b") | **[![CI](https://a.example/ci.svg)](https://a.example/ci)** |\n'.repeat(1000)}`,
  'a table of people in HTML': `<table>\n${'<tr><td align="center"><a href="https://a.example/u?v=4"><img src="https://a.example/u.png" alt="A B"/><br /><sub><b>A B</b></sub></a></td></tr>\n'.repeat(1000)}</table>\n`,
  'long paragraphs without spaces':
    `${'这是一段普通的中文说明，介绍系统的功能。'.repeat(50)}\n\n`.repeat(100),
  'a picture in the text': `![Plot](data:image/png;base64,${`iVBORw0KGgo+AAAA/${'NSUhEUgA'.repeat(6)}`.repeat(3000)})`,
  'a long file in a fence': `Here it is:\n\n\`\`\`json\n${'{ "a": [1, 2, "[b"], "c_d": "https://a.example/" },\n'.repeat(4900)}\`\`\`\n`,
  'a long table in a fence': `\`\`\`\n| Name | Size |\n|---|---|\n${'| a_b.c | 12 |\n'.repeat(4900)}\`\`\`\n`,
  'a list of links': '- [`src/a_b.ts`](https://a.example/src/a_b.ts), **new** [1]\n'.repeat(3000),
  'a log': '2026-12-24 08:28:13 [INFO] app.name: GET /v1/a took 12 ms (ok)\n'.repeat(250),
};

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});
beforeEach(() => {
  broken.text = null;
  vi.spyOn(console, 'error').mockImplementation(() => undefined);
});

describe('Markdown that nests too deeply or holds too much to render', () => {
  it.each(Object.entries({ ...DEEP, ...COSTLY }))('shows %s as written', (_name, text) => {
    const { container } = render(<Markdown text={text} />);
    expect(container.querySelector('pre')?.textContent).toBe(text);
  });

  it('shows it as written in a report and in a portrait too', () => {
    const text = DEEP['bullets on one line'];
    const written = { model: 'analysis-model', generated_at: '2026-11-06T12:00:00Z' };
    const report = render(
      <UsageInsightsReport
        result={{ ...written, analysis: text, sampled_requests: 3, scope: 'all users' }}
      />,
    );
    expect(report.container.querySelector('pre')?.textContent).toBe(text);

    const portrait = render(
      <UserPortraitCard
        portrait={{
          ...written,
          user_id: 'u-1',
          email: null,
          user_name: null,
          day: '2026-11-06',
          status: 'ok',
          stats: {},
          portrait: 'Mostly code.',
          summary: text,
          topics: [],
          labels: [],
          risk: 'none',
          concerns: null,
          sampled_requests: 3,
          error: null,
        }}
      />,
    );
    expect(portrait.container.querySelector('pre')?.textContent).toBe(text);
  });

  it('does not check an answer again for each piece once it is over a limit', () => {
    const costly = COSTLY['brackets that close nothing'];
    const { container, rerender } = render(<Markdown text={costly} />);
    rerender(<Markdown text={`${costly} b`} />);
    vi.mocked(costsTooMuch).mockClear();
    rerender(<Markdown text={`${costly} b\n\n**c**`} />);
    expect(container.querySelector('pre')?.textContent).toBe(`${costly} b\n\n**c**`);
    expect(costsTooMuch).not.toHaveBeenCalled();

    rerender(<Markdown text="**Another**" />);
    expect(screen.getByText('Another').tagName).toBe('STRONG');
  });

  it.each(Object.entries(REALISTIC))('renders %s', (_name, text) => {
    expect(nestsTooDeep(text)).toBe(false);
    expect(costsTooMuch(text)).toBe(false);
  });
});

describe('Markdown that fails to render', () => {
  it('is shown as written, and rendered again once the text changes', () => {
    broken.text = 'odd';
    const { container, rerender } = render(<Markdown text="**odd**" />);
    expect(container.querySelector('pre')).toHaveTextContent('**odd**');

    broken.text = null;
    rerender(<Markdown text="**odd** no more" />);
    expect(screen.getByText('odd').tagName).toBe('STRONG');
    expect(container.querySelector('pre')).toBeNull();
  });

  it('is shown as written when the parser already fails while its cost is worked out', () => {
    broken.text = 'odd';
    const text = `odd ${'a '.repeat(7200)}`;
    const { container } = render(<Markdown text={text} />);
    expect(container.querySelector('pre')?.textContent).toBe(text);
  });
});
