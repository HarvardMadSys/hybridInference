// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { PublicStats } from '@/lib/api/publicStats';
import { CountryMap } from './CountryMap';
import { levelStep, NO_REQUESTS_FILL } from './format';

// The atlas the page serves, so the map is drawn as a reader sees it.
const ATLAS = readFileSync(resolve(__dirname, '../../../public/atlas/countries-110m.json'), 'utf8');

const countries: PublicStats['countries'] = {
  total: 3,
  total_min_requests: 2,
  continents: 3,
  weekly: [],
  top: [{ code: 'USA', alpha2: 'US', share: 0.45 }],
  all: [
    { code: 'USA', alpha2: 'US', continent: 'NA', level: 5 },
    { code: 'KEN', alpha2: 'KE', continent: 'AF', level: 1 },
    // Too small for the atlas to have a shape for.
    { code: 'SGP', alpha2: 'SG', continent: 'AS', level: 3 },
  ],
};

function serveAtlas(response: Response) {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(response));
}

async function drawMap() {
  const view = render(<CountryMap countries={countries} />);
  await screen.findByRole('img', { name: /^World map of the 3 countries and territories/ });
  const svg = view.container.querySelector('svg') as SVGSVGElement;
  const place = (code: string) => svg.querySelector(`[data-code="${code}"]`) as Element;
  return { svg, place, path: (code: string) => svg.querySelector(`path[data-code="${code}"]`) };
}

describe('CountryMap', () => {
  beforeEach(() => {
    serveAtlas(new Response(ATLAS, { status: 200 }));
    // jsdom lays nothing out; the map fills the width of its card.
    vi.spyOn(Element.prototype, 'clientWidth', 'get').mockReturnValue(800);
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('shades each country by its level and dots the places too small to draw', async () => {
    const { svg, path } = await drawMap();

    expect(fetch).toHaveBeenCalledWith('/atlas/countries-110m.json', expect.anything());
    expect(svg).toHaveAttribute('width', '800');
    expect(path('USA')).toHaveAttribute('fill', levelStep(5, 'light').fill);
    expect(path('KEN')).toHaveAttribute('fill', levelStep(1, 'light').fill);
    expect(path('FRA')).toHaveAttribute('fill', NO_REQUESTS_FILL.light);
    // Antarctica would take a band of the map for nobody.
    expect(path('ATA')).toBeNull();
    expect(path('SGP')).toBeNull();
    expect(svg.querySelector('circle[data-code="SGP"]')).not.toBeNull();
  });

  it('names the place under the pointer, with its share when it is among the top', async () => {
    const { place } = await drawMap();
    const point = { clientX: 120, clientY: 90, pointerType: 'mouse' };

    fireEvent.pointerMove(place('USA'), point);
    expect(screen.getByRole('status')).toHaveTextContent(/^United States · 45% of requests$/);

    fireEvent.pointerMove(place('SGP'), point);
    expect(screen.getByRole('status')).toHaveTextContent(/^Singapore$/);

    // A country nobody sent requests from has nothing to tell.
    fireEvent.pointerMove(place('FRA'), point);
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
  });

  it('keeps a tapped name after the finger lifts, but not a hovered one after the mouse leaves', async () => {
    const { place } = await drawMap();

    fireEvent.pointerDown(place('KEN'), { clientX: 500, clientY: 200, pointerType: 'touch' });
    fireEvent.pointerOut(place('KEN'), { pointerType: 'touch', relatedTarget: document.body });
    expect(screen.getByRole('status')).toHaveTextContent(/^Kenya$/);

    fireEvent.pointerMove(place('KEN'), { clientX: 500, clientY: 200, pointerType: 'mouse' });
    fireEvent.pointerOut(place('KEN'), { pointerType: 'mouse', relatedTarget: document.body });
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
  });

  it('leaves the map out when the atlas cannot be loaded', async () => {
    serveAtlas(new Response('', { status: 404 }));
    const { container } = render(<CountryMap countries={countries} />);

    await vi.waitFor(() => expect(container.querySelector('.animate-pulse')).toBeNull());
    expect(screen.queryByRole('img')).not.toBeInTheDocument();
  });
});
