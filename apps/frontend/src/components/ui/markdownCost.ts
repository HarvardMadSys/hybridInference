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

/** What the parser looks for inside a paragraph. */
const INLINE =
  'attention autolink characterEscape characterReference codeText emailAutolink gfmFootnoteCall ' +
  'gfmPotentialFootnoteCall hardBreakEscape htmlText labelEnd labelStartImage labelStartLink ' +
  'protocolAutolink strikethrough tasklistCheck wwwAutolink';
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

/** What the lines open. A table's row is drawn with at least the header's columns. */
function blocksIn(part: string): number {
  let blocks = 0;
  let columns = 0;
  for (const line of part.split('\n')) {
    const start = BLOCK_START.exec(line);
    if (start) blocks += count(start[0], CONTAINER) || 1;
    if (DELIMITER_ROW.test(line)) {
      columns = Math.max(columns, count(line, /-+/g));
      // The header above, and what a table is made of besides its rows.
      blocks += columns + 4;
    }
    if (columns > 0) blocks += 1 + Math.max(columns, inner(line) + 1);
  }
  return Math.max(blocks, 1);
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

/** The paragraphs, headings and cells that the parser finds when it looks for nothing in them. */
function paragraphsOf(text: string): string[] {
  const texts: string[] = [];
  const take = ({ type, position, children }: MarkdownNode) => {
    if (TEXTS.has(type)) texts.push(text.slice(position?.start.offset, position?.end.offset));
    else children?.forEach(take);
  };
  function takeTexts(this: unknown) {
    const data = (this as { data(): ParserData }).data();
    data.micromarkExtensions?.push({ disable: { null: INLINE.split(' ') } });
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
  if (sum(parts, blocksIn) > MAX_BLOCKS) return true;
  if (sum(parts, (part) => part.split('\n').length ** 2) > MAX_LINES ** 2) return true;
  if (sum(parts.flatMap(rowsOf), workIn) <= MAX_WORDS ** 2) return false;
  // Parts are more than paragraphs: code, HTML and other tables too. So ask the parser.
  try {
    return sum(paragraphsOf(text), workIn) > MAX_WORDS ** 2;
  } catch {
    // The text overwhelms the parser, or an update changed what `paragraphsOf` relies on.
    return true;
  }
}
