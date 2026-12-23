/** Room around the line, inside the box. */
const PADDING = 5;

/**
 * The line's path. A null is a gap, and a day with none beside it is still a
 * dot: the zero-length segment is drawn by the round line cap.
 */
function linePath(values: Array<number | null>, width: number, height: number): string {
  const max = Math.max(0, ...values.map((value) => value ?? 0));
  const innerWidth = width - 2 * PADDING;
  const innerHeight = height - 2 * PADDING;
  // One value, or nothing but zeros, has no scale of its own: it goes in the middle.
  const x = (index: number) =>
    PADDING + innerWidth * (values.length > 1 ? index / (values.length - 1) : 0.5);
  const y = (value: number) => PADDING + innerHeight * (max > 0 ? 1 - value / max : 0.5);
  return values
    .map((value, index) => {
      if (value === null) return '';
      const point = `${x(index).toFixed(2)},${y(value).toFixed(2)}`;
      return index > 0 && values[index - 1] !== null ? `L${point}` : `M${point}h0`;
    })
    .join('');
}

/**
 * A row's small trend line: one value for each day, the oldest first. It has
 * no axis and no figures; the columns beside it carry the amounts. Drawn as
 * plain SVG: a table has one in each of its up to 500 rows.
 */
export function Sparkline({
  values,
  label,
  width = 60,
  height = 16,
  color = '#9ca3af', // neutral grey-400
}: {
  values: Array<number | null>;
  /** What the line shows, for a screen reader. */
  label: string;
  width?: number;
  height?: number;
  color?: string;
}) {
  if (!values || values.length === 0) {
    return <span className="text-xs text-gray-300">—</span>;
  }
  return (
    <svg
      role="img"
      aria-label={label}
      width={width}
      height={height}
      viewBox={`0 0 ${width} ${height}`}
      className="block"
    >
      <path
        d={linePath(values, width, height)}
        fill="none"
        stroke={color}
        strokeWidth={1.5}
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}
