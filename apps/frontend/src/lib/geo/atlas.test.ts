import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ATLAS_URL, loadAtlas, prepareAtlas, SMALL_TERRITORY_COORDINATES } from './atlas';

// The file the site serves at ATLAS_URL.
const bundled: unknown = JSON.parse(
  readFileSync(resolve(__dirname, '../../../public', `.${ATLAS_URL}`), 'utf8'),
);

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('prepareAtlas', () => {
  it('keys each country of the bundled atlas by its alpha-3 code, with a point to mark it', () => {
    const atlas = prepareAtlas(bundled);

    expect(atlas.byId.size).toBe(atlas.countries.length);
    expect(atlas.byId.get('USA')?.properties?.name_long).toBe('United States');
    expect(atlas.coordinates.get('USA')).toEqual([expect.any(Number), expect.any(Number)]);
    // Places too small for a shape at this scale still have a point.
    for (const [id, point] of Object.entries(SMALL_TERRITORY_COORDINATES)) {
      expect(atlas.byId.has(id)).toBe(false);
      expect(atlas.coordinates.get(id)).toEqual(point);
    }
  });

  it('refuses a file that is not a world atlas', () => {
    expect(() => prepareAtlas(null)).toThrow('The bundled world atlas is invalid');
    expect(() => prepareAtlas({ type: 'Topology', objects: {} })).toThrow(
      'The bundled world atlas has no countries',
    );
  });
});

describe('loadAtlas', () => {
  it('fetches the bundled atlas', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true, json: async () => bundled }));
    const atlas = await loadAtlas(new AbortController().signal);
    expect(fetch).toHaveBeenCalledWith(ATLAS_URL, { signal: expect.any(AbortSignal) });
    expect(atlas.byId.has('KEN')).toBe(true);
  });

  it('reports a failed load with its status', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false, status: 404 }));
    await expect(loadAtlas(new AbortController().signal)).rejects.toThrow(
      'World atlas failed to load (HTTP 404)',
    );
  });
});
