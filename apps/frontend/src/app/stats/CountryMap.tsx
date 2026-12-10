'use client';

// Loaded via next/dynamic from StatsContent, like StatsCharts: d3-geo and the
// world atlas stay out of the page's first chunk.
import { geoEqualEarth, geoPath } from 'd3';
import {
  memo,
  useEffect,
  useMemo,
  useRef,
  useState,
  type CSSProperties,
  type PointerEvent,
} from 'react';
import { useTheme } from '@/components/providers/ThemeProvider';
import type { PublicStats } from '@/lib/api/publicStats';
import { loadAtlas, type PreparedAtlas } from '@/lib/geo/atlas';
import { fill } from '@/lib/utils/interpolate';
import { CARD_SURFACE, levelStep, MAP_ASPECT, NO_REQUESTS_FILL, type Appearance } from './format';
import { useStatsFormat } from './useStatsFormat';

type Countries = PublicStats['countries'];

/** Antarctica would take a band of the map; anyone counted there is in the list. */
const LEFT_OUT = 'ATA';
/** A place too small to have a shape is a dot of this radius, in pixels. */
const DOT_RADIUS = 4;
/** The dot answers the pointer this far out, so it can be found. */
const DOT_REACH = 10;

interface Shape {
  code: string;
  d: string;
}

interface Dot {
  code: string;
  x: number;
  y: number;
}

interface Drawing {
  width: number;
  height: number;
  top: number;
  shapes: Shape[];
  dots: Dot[];
}

interface Hover {
  code: string;
  x: number;
  y: number;
}

/** The atlas projected to fill `width`, and a dot for each place seen that has no shape. */
function draw(atlas: PreparedAtlas, width: number, seen: Countries['all']): Drawing {
  const land = atlas.countries.filter((c) => c.properties?.id && c.properties.id !== LEFT_OUT);
  const collection = { type: 'FeatureCollection' as const, features: land };
  const projection = geoEqualEarth().fitWidth(width, collection);
  const path = geoPath(projection).digits(1);
  const [[, top], [, bottom]] = path.bounds(collection);
  const shapes = land.map((c) => ({ code: c.properties?.id ?? '', d: path(c) ?? '' }));
  const dots: Dot[] = [];
  for (const country of seen) {
    if (atlas.byId.has(country.code)) continue;
    const at = atlas.coordinates.get(country.code);
    const point = at ? projection(at) : null;
    if (point) dots.push({ code: country.code, x: point[0], y: point[1] });
  }
  return { width, height: Math.max(1, Math.ceil(bottom - top)), top, shapes, dots };
}

/** Every country, shaded by its level. */
function LandShapes({
  drawing,
  levels,
  appearance,
}: {
  drawing: Drawing;
  levels: Map<string, number>;
  appearance: Appearance;
}) {
  return (
    <g>
      {drawing.shapes.map((shape) => {
        const level = levels.get(shape.code);
        return (
          <path
            key={shape.code}
            d={shape.d}
            data-code={shape.code}
            fill={level ? levelStep(level, appearance).fill : NO_REQUESTS_FILL[appearance]}
            // Neighbours are parted by a hairline of the card, not a border.
            stroke={CARD_SURFACE}
            strokeWidth={0.75}
            strokeLinejoin="round"
          />
        );
      })}
      {drawing.dots.map((dot) => (
        <g key={dot.code}>
          <circle
            cx={dot.x}
            cy={dot.y}
            r={DOT_RADIUS}
            fill={levelStep(levels.get(dot.code) ?? 1, appearance).fill}
            stroke={CARD_SURFACE}
            strokeWidth={1.5}
          />
          <circle data-code={dot.code} cx={dot.x} cy={dot.y} r={DOT_REACH} fill="transparent" />
        </g>
      ))}
    </g>
  );
}

/** Drawn once per size and appearance, not on every move of the pointer. */
const Land = memo(LandShapes);

/**
 * The countries and territories requests came from, on a world map shaded by
 * level. Hover or tap one for its name, and its share when it is among the
 * top. The map adds no number the list beside it lacks, so it is an image to
 * assistive technology.
 */
export function CountryMap({ countries }: { countries: Countries }): JSX.Element {
  const f = useStatsFormat();
  const { t } = f;
  const appearance = useTheme().resolvedTheme;
  const frame = useRef<HTMLDivElement>(null);
  const [width, setWidth] = useState(0);
  const [atlas, setAtlas] = useState<PreparedAtlas | null>(null);
  const [failed, setFailed] = useState(false);
  const [hover, setHover] = useState<Hover | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    loadAtlas(controller.signal).then(setAtlas, () => {
      if (!controller.signal.aborted) setFailed(true);
    });
    return () => controller.abort();
  }, []);

  useEffect(() => {
    const element = frame.current;
    if (!element) return undefined;
    const measure = () => setWidth(element.clientWidth);
    measure();
    if (typeof ResizeObserver === 'undefined') return undefined;
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => observer.disconnect();
  }, []);

  const rows = useMemo(() => new Map(countries.all.map((c) => [c.code, c])), [countries.all]);
  const levels = useMemo(
    () => new Map(countries.all.map((c) => [c.code, c.level])),
    [countries.all],
  );
  const shares = useMemo(
    () => new Map(countries.top.map((c) => [c.code, c.share])),
    [countries.top],
  );
  const drawing = useMemo(
    () => (atlas && width > 0 ? draw(atlas, width, countries.all) : null),
    [atlas, width, countries.all],
  );

  const track = (event: PointerEvent<SVGSVGElement>) => {
    const code = event.target instanceof Element ? event.target.getAttribute('data-code') : null;
    if (!code || !rows.has(code)) {
      setHover(null);
      return;
    }
    const box = event.currentTarget.getBoundingClientRect();
    setHover({ code, x: event.clientX - box.left, y: event.clientY - box.top });
  };
  const leave = (event: PointerEvent<SVGSVGElement>) => {
    // A lifted finger leaves too; keep what it tapped until it taps elsewhere.
    if (event.pointerType === 'mouse') setHover(null);
  };

  const hovered = hover ? rows.get(hover.code) : undefined;
  const shape = hover && drawing ? drawing.shapes.find((s) => s.code === hover.code) : undefined;
  const dot = hover && drawing ? drawing.dots.find((d) => d.code === hover.code) : undefined;
  const share = hover ? shares.get(hover.code) : undefined;
  // Open the tooltip away from the nearer edges, so it stays on the card.
  const tipStyle: CSSProperties | undefined =
    hover && drawing
      ? {
          ...(hover.x < drawing.width / 2
            ? { left: hover.x + 12 }
            : { right: drawing.width - hover.x + 12 }),
          ...(hover.y > 40 ? { bottom: drawing.height - hover.y + 12 } : { top: hover.y + 12 }),
        }
      : undefined;

  return (
    <div
      ref={frame}
      className="relative"
      style={drawing || failed ? undefined : { aspectRatio: MAP_ASPECT }}
    >
      {!drawing && !failed && (
        <div className="h-full w-full animate-pulse rounded-lg bg-gray-50" aria-hidden="true" />
      )}
      {drawing && (
        <svg
          role="img"
          aria-label={fill(
            t(
              'stats.countries.map',
              'World map of the {count} countries and territories requests came from, shaded by how many requests each sent. The list below names them all.',
            ),
            { count: f.whole(countries.total) },
          )}
          width={drawing.width}
          height={drawing.height}
          viewBox={`0 ${drawing.top} ${drawing.width} ${drawing.height}`}
          className="block max-w-full touch-manipulation"
          onPointerMove={track}
          onPointerDown={track}
          onPointerLeave={leave}
        >
          <Land drawing={drawing} levels={levels} appearance={appearance} />
          {shape && (
            <path
              d={shape.d}
              fill="none"
              stroke="currentColor"
              strokeWidth={1.5}
              strokeLinejoin="round"
              pointerEvents="none"
              className="text-gray-900"
            />
          )}
          {dot && (
            <circle
              cx={dot.x}
              cy={dot.y}
              r={DOT_RADIUS + 1.5}
              fill="none"
              stroke="currentColor"
              strokeWidth={1.5}
              pointerEvents="none"
              className="text-gray-900"
            />
          )}
        </svg>
      )}
      {hovered && tipStyle && (
        <div
          role="status"
          className="pointer-events-none absolute z-10 whitespace-nowrap rounded-md border border-gray-200 bg-white px-2 py-1 text-xs shadow-sm"
          style={tipStyle}
        >
          <span className="font-semibold text-gray-950">
            {f.country(hovered.code, hovered.alpha2)}
          </span>
          {share !== undefined && (
            <span className="text-gray-600">
              {' · '}
              {fill(t('stats.countries.map_share', '{share} of requests'), {
                share: f.percent(share),
              })}
            </span>
          )}
        </div>
      )}
    </div>
  );
}
