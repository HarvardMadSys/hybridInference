/**
 * The hero illustration: requests leave the clients on the left, pass through
 * the gateway in the middle and reach local GPUs and cloud providers on the
 * right. Decorative only, so it is hidden from assistive technology, and it
 * draws no words, so it needs no translation.
 *
 * Its neutral colours come from `.landing-art` (globals.css), which the
 * console's dark theme re-points; the accent comes from Tailwind's `crimson`,
 * which follows the distribution's branding.
 */

const NODE_W = 136;
const NODE_H = 72;
const LEFT_X = 16;
const RIGHT_X = 408;
const ROWS = [40, 184, 328];

const GATEWAY = { x: 218, y: 156, w: 124, h: 128 };
const GATEWAY_MID = GATEWAY.y + GATEWAY.h / 2;
const ENTRY_OFFSETS = [-28, 0, 28];

/** One card: a tinted icon tile and two placeholder lines of text. */
function Node({ x, y, children }: { x: number; y: number; children: React.ReactNode }) {
  return (
    <g>
      <rect className="art-surface" x={x} y={y} width={NODE_W} height={NODE_H} rx={12} />
      <rect className="fill-crimson/10" x={x + 14} y={y + 18} width={36} height={36} rx={8} />
      <g
        className="stroke-crimson"
        fill="none"
        strokeWidth={1.8}
        strokeLinecap="round"
        strokeLinejoin="round"
        transform={`translate(${x + 20} ${y + 24})`}
      >
        {children}
      </g>
      <rect className="art-muted" x={x + 62} y={y + 26} width={56} height={6} rx={3} />
      <rect className="art-muted" x={x + 62} y={y + 40} width={36} height={6} rx={3} />
    </g>
  );
}

/** The curve from a card's edge to the gateway's, in both directions. */
function wire(fromX: number, fromY: number, toX: number, toY: number): string {
  const mid = (fromX + toX) / 2;
  return `M${fromX} ${fromY} C${mid} ${fromY} ${mid} ${toY} ${toX} ${toY}`;
}

const WIRES = ROWS.flatMap((y, i) => [
  wire(LEFT_X + NODE_W, y + NODE_H / 2, GATEWAY.x, GATEWAY_MID + ENTRY_OFFSETS[i]),
  wire(GATEWAY.x + GATEWAY.w, GATEWAY_MID + ENTRY_OFFSETS[i], RIGHT_X, y + NODE_H / 2),
]);

export function HeroArt({ className = '' }: { className?: string }): JSX.Element {
  const pins = [0, 1, 2, 3, 4];
  return (
    <svg
      className={`landing-art h-auto w-full ${className}`}
      viewBox="0 0 560 440"
      fill="none"
      aria-hidden
      focusable="false"
    >
      {/* The wires, then the requests moving along them. */}
      {WIRES.map((d) => (
        <path key={`base-${d}`} className="art-line" d={d} strokeWidth={1.5} />
      ))}
      {WIRES.map((d, i) => (
        <path
          key={`flow-${d}`}
          className="art-flow stroke-crimson"
          d={d}
          strokeWidth={1.8}
          strokeLinecap="round"
          style={{ animationDelay: `${-0.23 * i}s` }}
        />
      ))}

      {/* Clients: a terminal, code, a chat. */}
      <Node x={LEFT_X} y={ROWS[0]}>
        <path d="M3 5l6 6-6 6M12 17h9" />
      </Node>
      <Node x={LEFT_X} y={ROWS[1]}>
        <path d="M8 6L2 12l6 6M16 6l6 6-6 6M13.5 4l-3 16" />
      </Node>
      <Node x={LEFT_X} y={ROWS[2]}>
        <path d="M4 5h16a1.5 1.5 0 011.5 1.5v9A1.5 1.5 0 0120 17h-9l-5 4v-4H4a1.5 1.5 0 01-1.5-1.5v-9A1.5 1.5 0 014 5z" />
        <path d="M7 10h10M7 13h6" />
      </Node>

      {/* Targets: a GPU, a server rack, a cloud provider. */}
      <Node x={RIGHT_X} y={ROWS[0]}>
        <rect x="1" y="5" width="22" height="14" rx="2" />
        <circle cx="8" cy="12" r="3.5" />
        <circle cx="16" cy="12" r="3.5" />
      </Node>
      <Node x={RIGHT_X} y={ROWS[1]}>
        <rect x="2" y="3" width="20" height="7" rx="1.5" />
        <rect x="2" y="14" width="20" height="7" rx="1.5" />
        <path d="M6 6.5h.01M6 17.5h.01" strokeWidth={2.6} />
      </Node>
      <Node x={RIGHT_X} y={ROWS[2]}>
        <path d="M7 19h10.5a4.5 4.5 0 00.6-8.96A6 6 0 006.4 9.1 5 5 0 007 19z" />
      </Node>

      {/* The gateway: a chip whose pins carry the wires in and out. */}
      <g>
        {pins.map((p) => (
          <g key={p} className="art-line" strokeWidth={2} strokeLinecap="round">
            <path d={`M${GATEWAY.x + 26 + p * 18} ${GATEWAY.y - 8}v8`} />
            <path d={`M${GATEWAY.x + 26 + p * 18} ${GATEWAY.y + GATEWAY.h}v8`} />
          </g>
        ))}
        <rect
          className="art-surface"
          x={GATEWAY.x}
          y={GATEWAY.y}
          width={GATEWAY.w}
          height={GATEWAY.h}
          rx={20}
          strokeWidth={1.5}
        />
        <rect
          className="fill-crimson/10 stroke-crimson/40"
          x={GATEWAY.x + 14}
          y={GATEWAY.y + 14}
          width={GATEWAY.w - 28}
          height={GATEWAY.h - 28}
          rx={14}
        />
        {/* One request in, three routes out. */}
        <g
          className="stroke-crimson"
          strokeWidth={2.4}
          strokeLinecap="round"
          strokeLinejoin="round"
          transform={`translate(${GATEWAY.x + GATEWAY.w / 2 - 24} ${GATEWAY_MID - 24})`}
        >
          <path d="M4 24h14" />
          <path d="M18 24c8 0 8-14 18-14M18 24h18M18 24c8 0 8 14 18 14" />
          <path d="M32 6l4 4-4 4M32 20l4 4-4 4M32 34l4 4-4 4" />
        </g>
        {ENTRY_OFFSETS.map((offset) => (
          <g key={offset} className="fill-crimson">
            <circle cx={GATEWAY.x} cy={GATEWAY_MID + offset} r={3} />
            <circle cx={GATEWAY.x + GATEWAY.w} cy={GATEWAY_MID + offset} r={3} />
          </g>
        ))}
      </g>
    </svg>
  );
}
