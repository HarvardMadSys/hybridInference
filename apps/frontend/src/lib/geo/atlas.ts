import { geoCentroid } from 'd3';
import type { Feature, Geometry } from 'geojson';
import { feature } from 'topojson-client';
import type { GeometryCollection, Topology } from 'topojson-specification';

/**
 * The bundled world atlas (`public/atlas/countries-110m.json`), shared by the
 * admin request-origins globe and the public /stats map. Each country is keyed
 * by its ISO 3166-1 alpha-3 code, the code the gateway records.
 */
export const ATLAS_URL = '/atlas/countries-110m.json';

export interface AtlasProperties {
  id?: string;
  name?: string;
  name_long?: string;
}

type AtlasTopology = Topology<{ features: GeometryCollection<AtlasProperties> }>;
export type CountryFeature = Feature<Geometry, AtlasProperties>;

export interface PreparedAtlas {
  countries: CountryFeature[];
  byId: Map<string, CountryFeature>;
  coordinates: Map<string, [number, number]>;
}

/**
 * A point for each place too small to have a shape at the atlas's 1:110m scale,
 * so it can still be marked. Longitude, then latitude.
 */
export const SMALL_TERRITORY_COORDINATES: Readonly<Record<string, [number, number]>> = {
  SGP: [103.82, 1.35],
  HKG: [114.17, 22.3],
  MAC: [113.55, 22.2],
  BHR: [50.55, 26.05],
  MLT: [14.44, 35.9],
  MUS: [57.55, -20.3],
  MDV: [73.5, 4.2],
  AND: [1.52, 42.55],
  LIE: [9.55, 47.15],
  MCO: [7.42, 43.73],
  SMR: [12.45, 43.94],
  BRB: [-59.55, 13.18],
};

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === 'object';
}

export function prepareAtlas(raw: unknown): PreparedAtlas {
  if (!isRecord(raw) || raw.type !== 'Topology' || !isRecord(raw.objects)) {
    throw new Error('The bundled world atlas is invalid');
  }
  const topology = raw as unknown as AtlasTopology;
  if (!topology.objects.features) throw new Error('The bundled world atlas has no countries');
  const collection = feature<AtlasProperties>(topology, topology.objects.features);
  if (collection.type !== 'FeatureCollection') {
    throw new Error('The bundled world atlas has an unexpected shape');
  }
  const countries = collection.features as CountryFeature[];
  const byId = new Map<string, CountryFeature>();
  const coordinates = new Map<string, [number, number]>();
  for (const country of countries) {
    const id = country.properties?.id;
    if (!id) continue;
    byId.set(id, country);
    const centroid = geoCentroid(country);
    if (centroid.every(Number.isFinite)) coordinates.set(id, centroid as [number, number]);
  }
  for (const [id, coordinate] of Object.entries(SMALL_TERRITORY_COORDINATES)) {
    coordinates.set(id, coordinate);
  }
  return { countries, byId, coordinates };
}

export async function loadAtlas(signal: AbortSignal): Promise<PreparedAtlas> {
  const response = await fetch(ATLAS_URL, { signal });
  if (!response.ok) throw new Error(`World atlas failed to load (HTTP ${response.status})`);
  return prepareAtlas(await response.json());
}
