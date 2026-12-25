// Whether a Markdown text holds too much for the page to draw, however shallow it is. What takes
// long grows with the square of its blocks and, inside a paragraph, of its words and marks. Each
// limit stands for a second or two of work, and is well above what ordinary documents hold.

import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';

/** Paragraphs, headings, list items and the like, and the rows and cells of tables. */
const MAX_BLOCKS = 10_000;
/** Lines without a blank one between them. Of several such parts, the squares are added up. */
const MAX_LINES = 5_000;
/** Words and marks in a paragraph. Of several paragraphs, the squares are added up. */
const MAX_WORDS = 7_000;

/** What surely ends a paragraph: a blank line, or an empty quote, a heading or an item after it. */
const PARAGRAPH_END = /\n(?:[ \t]*\n)+|\n(?= {0,3}(?:(?:> ?)+\n|#{1,6} |(?:[-+*]|1[.)]) +\S))/;
/** A mark that can open a block, and the list and quote marks after it. */
const BLOCK_START = /^[ \t]*(?:[-+*>#=`~<[_]|\d{1,9}[.)])[-+*>\d.) \t]*/;
const CONTAINER = />|(?:[-+*]|\d[.)])(?=[ \t])/g;
/** What may be the row under a table's header, and what is one if the header is as wide. */
const DELIMITER_ROW = /^(?=.*[|:])[-|:> \t]+$/;
const DELIMITERS = /^\|(?: *:?-+:? *\|)+$/;
const WORD_OR_MARK = /[a-z\d/]+|[\u0080-\uffff]+|\S/gi;
/** An address may begin with an `h` inside a word too, after a digit or a slash. */
const ADDRESS_START = /[\d/]h/gi;

/** What Markdown looks for inside a paragraph, without what GitHub adds. */
const INLINE =
  'attention autolink characterEscape characterReference codeText hardBreakEscape htmlText ' +
  'labelEnd labelStartImage labelStartLink';
/** Without these too, all lines of a table are in one paragraph. */
const TABLE = 'definition setextUnderline table';
const TEXTS = new Set(['paragraph', 'heading', 'tableCell']);

interface MarkdownNode {
  type: string;
  position?: { start: { offset?: number }; end: { offset?: number } };
  children?: MarkdownNode[];
}

interface ParserData {
  micromarkExtensions?: object[];
  fromMarkdownExtensions?: { transforms?: unknown }[][];
}

const count = (text: string, what: RegExp) => text.match(what)?.length ?? 0;
const sum = (texts: readonly string[], of: (text: string) => number) =>
  texts.reduce((total, text) => total + of(text), 0);
/** The marks between a row's cells. */
const inner = (row: string) => {
  const cells = row.trim().slice(1, -1);
  return count(cells.replace(/\\[\\|]/g, ''), /\|/g);
};

/** What the lines open, tables aside. */
function blocksIn(part: string): number {
  let blocks = 0;
  for (const line of part.split('\n')) {
    const start = BLOCK_START.exec(line);
    if (start) blocks += count(start[0], CONTAINER) || 1;
  }
  return Math.max(blocks, 1);
}

/** The rows and cells of a table in it. A row is drawn with at least the header's columns. */
function cellsIn(part: string): number {
  let cells = 0;
  let columns = 0;
  for (const line of part.split('\n')) {
    if (DELIMITER_ROW.test(line)) {
      columns = Math.max(columns, count(line, /-+/g));
      // The header above, and what a table is made of besides its rows.
      cells += columns + 4;
    }
    if (columns > 0) cells += 1 + Math.max(columns, inner(line) + 1);
  }
  return cells;
}

/** The rows of what is a table for certain, since no text goes on from one to the next. */
function rowsOf(part: string): string | string[] {
  const rows = part.split('\n');
  const [header, delimiters = ''] = rows;
  // A single mark is no header.
  const sure = header.trim().length > 1 && inner(header) === inner(delimiters);
  return sure && DELIMITERS.test(delimiters) && rows.every((row) => row.startsWith('|'))
    ? rows
    : part;
}

/** The parser can go over a paragraph again at every word, and to its very end at some marks. */
const workIn = (text: string) =>
  (count(text, WORD_OR_MARK) + count(text, ADDRESS_START)) ** 2 +
  text.length * count(text, /[<`(]/g);

/** The paragraphs, headings and cells that the parser finds when it does not look for `ignored`. */
function paragraphsOf(text: string, ignored: string): string[] {
  const texts: string[] = [];
  const take = ({ type, position, children }: MarkdownNode) => {
    if (TEXTS.has(type)) texts.push(text.slice(position?.start.offset, position?.end.offset));
    else children?.forEach(take);
  };
  function takeTexts(this: unknown) {
    const data = (this as { data(): ParserData }).data();
    // GitHub's rules stop at every word, where an address may begin, even if they are ignored.
    data.micromarkExtensions = data.micromarkExtensions?.map((rules) => ({ ...rules, text: {} }));
    data.micromarkExtensions?.push({ disable: { null: ignored.split(' ') } });
    // The transforms look for addresses in the text.
    data.fromMarkdownExtensions = data.fromMarkdownExtensions?.map((extensions) =>
      extensions.filter((extension) => !extension.transforms),
    );
    return (tree: MarkdownNode) => {
      take(tree);
      // Nothing is left to draw.
      tree.children = [];
    };
  }
  ReactMarkdown({ children: text, remarkPlugins: [remarkGfm, takeTexts] });
  return texts;
}

export function costsTooMuch(source: string): boolean {
  const text = source.trimEnd().replace(/\r\n?/g, '\n');
  const parts = text.split(PARAGRAPH_END);
  const blocks = sum(parts, blocksIn);
  if (blocks > MAX_BLOCKS) return true;
  if (sum(parts, (part) => part.split('\n').length ** 2) > MAX_LINES ** 2) return true;
  const tooManyCells = (texts: string[]) => blocks + sum(texts, cellsIn) > MAX_BLOCKS;
  const tooManyWords = (texts: string[]) => sum(texts, workIn) > MAX_WORDS ** 2;
  try {
    // Parts are more than paragraphs and tables: code and HTML too. So ask the parser. To find the
    // cells is what takes long, so where they may be too many, it takes tables for paragraphs.
    return (
      (tooManyCells(parts) && tooManyCells(paragraphsOf(text, `${INLINE} ${TABLE}`))) ||
      (tooManyWords(parts.flatMap(rowsOf)) && tooManyWords(paragraphsOf(text, INLINE)))
    );
  } catch {
    // The text overwhelms the parser, or an update changed what `paragraphsOf` relies on.
    return true;
  }
}
