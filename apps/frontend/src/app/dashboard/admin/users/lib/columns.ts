// Optional metric columns of the admin Users table. User and Status are always
// shown; everything here can be hidden from the "Columns" menu, and the choice
// is remembered per browser.

export type ColumnId =
  | 'today'
  | 'trend'
  | 'month'
  | 'alltime'
  | 'requests'
  | 'tokens'
  | 'input'
  | 'output'
  | 'cacheHit'
  | 'avgTurns'
  | 'avgUserTurns'
  | 'askQuestion'
  | 'automation';

interface ColumnGroup {
  label: string;
  /** Its figures are amounts, so its heading names the currency. */
  money?: boolean;
  columns: Array<{ id: ColumnId; label: string }>;
}

export const COLUMN_GROUPS: ColumnGroup[] = [
  {
    label: 'Spend',
    money: true,
    columns: [
      { id: 'today', label: 'Today' },
      { id: 'trend', label: '7-day trend' },
      { id: 'month', label: 'Month' },
      { id: 'alltime', label: 'All-time' },
    ],
  },
  {
    label: 'Usage · all-time',
    columns: [
      { id: 'requests', label: 'Requests' },
      { id: 'tokens', label: 'Tokens' },
      { id: 'input', label: 'Input tokens' },
      { id: 'output', label: 'Output tokens' },
      { id: 'cacheHit', label: 'Cache hit ratio (approx.)' },
    ],
  },
  {
    label: 'Behavior',
    columns: [
      { id: 'avgTurns', label: 'Avg turns' },
      { id: 'avgUserTurns', label: 'Avg user turns' },
      { id: 'askQuestion', label: 'Ask-question' },
      { id: 'automation', label: 'Automation score' },
    ],
  },
];

/** A group's heading, with the deployment's currency where its columns are amounts. */
export function columnGroupLabel(group: ColumnGroup, currency: string): string {
  return group.money ? `${group.label} (${currency})` : group.label;
}

const ALL_IDS = new Set<string>(COLUMN_GROUPS.flatMap((g) => g.columns.map((c) => c.id)));

/** Parse a stored hidden-column list, dropping ids this version doesn't know. */
export function parseHiddenColumns(raw: string | null): ColumnId[] {
  if (!raw) return [];
  try {
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed.filter((v): v is ColumnId => typeof v === 'string' && ALL_IDS.has(v));
  } catch {
    return [];
  }
}
