import { withCoverageProfile } from '#lib/map/coverageProfile.ts';
import { config } from '#lib/config.ts';
import type { CoarseGeometry } from './coarseGeometry';

export type ScoreDomain = { min: number; max: number };
export type TileZoomRange = { min: number; max: number };
type CoarseSnapshotDescriptor = {
  format: 'arrow-ipc-v1';
  schema_version: number;
  resolution: 3;
  cells: number;
  url: string;
  systems: string[];
  metrics: string[];
  boundary_columns: string[];
};

type GapMeasure = 'gap' | 'gap_rr';
/** The phylogenetic-gap layer (`ark_pipeline.matrix.gap`), keyed measure → system. */
export type GapLayerDescriptor = {
  measures: GapMeasure[];
  systems: string[];
  score_domains: Record<GapMeasure, Record<string, ScoreDomain>>;
  species_normalized_score_domains: Record<GapMeasure, Record<string, ScoreDomain>>;
  res3: { url: string; cells: number };
  version: string;
};

export type MapMetadata = {
  score_domains: Record<string, ScoreDomain>;
  species_normalized_score_domains: Record<string, ScoreDomain>;
  available_resolutions?: Array<3 | 7>;
  complete_resolutions?: Array<3 | 7>;
  res7_delivery?: string;
  tile_layout?: string;
  tile_schema_version?: number;
  archive_version?: string;
  coverage_profile?: string;
  jurisdiction_assignment?: string;
  jurisdiction_score_domains?: Record<string, Record<string, ScoreDomain>>;
  boundary_assignment?: string;
  boundary_score_domains?: Record<string, Record<string, Record<string, ScoreDomain>>>;
  boundary_species_normalized_score_domains?: Record<
    string,
    Record<string, Record<string, ScoreDomain>>
  >;
  boundary_tile_properties?: Record<string, string>;
  resolution_tile_ranges?: Record<string, TileZoomRange>;
  res7_coverage_version?: number;
  coarse_snapshot?: CoarseSnapshotDescriptor;
  gap?: GapLayerDescriptor;
};

/**
 * An Arrow vector. Iterate it rather than calling `get` per row: `get` locates
 * the row's record batch each time, which takes seconds over the thousands of
 * small batches an Arrow file can hold.
 */
type ArrowColumn = Iterable<unknown> & { get: (index: number) => unknown };

export type CoarseSnapshot = {
  length: number;
  indices: Uint32Array;
  h3Indexes: string[];
  geometry: CoarseGeometry;
  metric: (prefix: string, name: string, index: number) => number;
  boundaryCodes: (framework: string, index: number) => readonly string[];
};

export type MapBundle = {
  metadata: MapMetadata;
  coarseSnapshot: CoarseSnapshot | null;
  staticBasemap: GeoJSON.FeatureCollection;
};

let metadataPromise: Promise<MapMetadata> | null = null;
let bundlePromise: Promise<MapBundle> | null = null;

async function loadStaticBasemap(): Promise<GeoJSON.FeatureCollection> {
  const response = await fetch('/data/boundaries/admin0.geojson');
  if (!response.ok) throw new Error(`Unable to load the global basemap (${response.status})`);
  return response.json() as Promise<GeoJSON.FeatureCollection>;
}

function getMapMetadata(): Promise<MapMetadata> {
  if (!metadataPromise) {
    metadataPromise = fetch(config.mapMetadataUrl)
      .then(async (response) => {
        if (!response.ok) throw new Error(`Unable to load map metadata (${response.status})`);
        return response.json() as Promise<MapMetadata>;
      })
      .catch((reason) => {
        metadataPromise = null;
        throw reason;
      });
  }
  return metadataPromise;
}

function stringList(value: unknown): readonly string[] {
  if (Array.isArray(value)) return value.map(String);
  if (value && typeof (value as { toArray?: unknown }).toArray === 'function') {
    return Array.from((value as { toArray: () => Iterable<unknown> }).toArray(), String);
  }
  return [];
}

function resolveSnapshotUrl(url: string): string {
  // Snapshot URLs are emitted by the tile API. Resolve relative descriptors
  // against the metadata endpoint, not the frontend page origin (the Vite
  // development server and API deliberately run on different ports).
  const metadataUrl = new URL(config.mapMetadataUrl, window.location.href);
  return withCoverageProfile(new URL(url, metadataUrl).toString());
}

async function fetchArrow(url: string, name: string) {
  const resolved = resolveSnapshotUrl(url);
  const [initialResponse, arrow] = await Promise.all([fetch(resolved), import('apache-arrow')]);
  // A failed response can outlive a development-server restart in the HTTP
  // cache. Retry that exceptional path from the network; successful hashed
  // artifacts remain cached normally via their immutable response headers.
  const response = initialResponse.ok
    ? initialResponse
    : await fetch(resolved, { cache: 'reload' });
  if (!response.ok) {
    throw new Error(`Unable to load the ${name} (${response.status} from ${resolved})`);
  }
  return arrow.tableFromIPC(await response.arrayBuffer());
}

const gapSystemPrefixes: Record<string, string> = {
  all: 'a',
  terrestrial: 't',
  freshwater: 'f',
  marine: 'm'
};

/**
 * Gap columns aligned to the snapshot rows, keyed like snapshot metrics
 * (`a_gap`, `m_gap_rr`). A coarse cell absent from the layer scores 0: the
 * layer covers every cell with species, so absence means no species.
 */
async function loadGapColumns(
  descriptor: GapLayerDescriptor,
  h3Indexes: readonly string[]
): Promise<Map<string, Float32Array>> {
  const table = await fetchArrow(descriptor.res3.url, 'coarse gap layer');
  const h3Column = table.getChild('h3_index') as ArrowColumn | null;
  if (!h3Column || table.numRows !== descriptor.res3.cells) {
    throw new Error('The coarse gap layer does not match its metadata');
  }
  const rows = new Map<string, number>();
  let row = 0;
  for (const h3Index of h3Column) rows.set(String(h3Index), row++);
  const positions = Int32Array.from(h3Indexes, (h3Index) => rows.get(h3Index) ?? -1);
  const columns = new Map<string, Float32Array>();
  for (const measure of descriptor.measures) {
    for (const system of descriptor.systems) {
      const column = table.getChild(`${measure}__${system}`) as ArrowColumn | null;
      const prefix = gapSystemPrefixes[system];
      if (!column || !prefix)
        throw new Error(`The coarse gap layer is missing ${measure}__${system}`);
      const values = Float32Array.from(column, (value) => Number(value ?? 0));
      columns.set(
        `${prefix}_${measure}`,
        Float32Array.from(positions, (row) => (row < 0 ? 0 : values[row]))
      );
    }
  }
  return columns;
}

function coarseGeometryOffMainThread(h3Indexes: string[]): Promise<CoarseGeometry> {
  return new Promise<CoarseGeometry>((resolve, reject) => {
    const worker = new Worker(new URL('./coarseGeometry.worker.ts', import.meta.url), {
      type: 'module'
    });
    worker.onmessage = (event: MessageEvent<CoarseGeometry>) => {
      worker.terminate();
      resolve(event.data);
    };
    worker.onerror = (event) => {
      worker.terminate();
      reject(new Error(event.message || 'Unable to build the coarse map geometry'));
    };
    worker.postMessage(h3Indexes);
  }).catch(async (reason) => {
    // A blocked worker costs one slow first frame, not a broken map. The
    // dynamic import keeps h3-js out of the pages that only warm the map.
    console.error(reason);
    const { buildCoarseGeometry } = await import('./coarseGeometry');
    return buildCoarseGeometry(h3Indexes);
  });
}

async function loadCoarseSnapshot(
  descriptor: CoarseSnapshotDescriptor,
  gap: GapLayerDescriptor | undefined
): Promise<CoarseSnapshot> {
  const table = await fetchArrow(descriptor.url, 'global coarse map');
  const h3Column = table.getChild('h3_index') as ArrowColumn | null;
  if (!h3Column || table.numRows !== descriptor.cells) {
    throw new Error('The global coarse map snapshot does not match its metadata');
  }
  const metricColumns = new Map<string, ArrowColumn>();
  for (const prefix of descriptor.systems) {
    for (const metric of descriptor.metrics) {
      const name = `${prefix}_${metric}`;
      const column = table.getChild(name) as ArrowColumn | null;
      if (!column) throw new Error(`The global coarse map is missing ${name}`);
      metricColumns.set(name, column);
    }
  }
  const boundaryColumns = new Map<string, ArrowColumn>();
  for (const framework of descriptor.boundary_columns) {
    const column = table.getChild(framework) as ArrowColumn | null;
    if (column) boundaryColumns.set(framework, column);
  }
  const h3Indexes = Array.from(h3Column, String);
  const [gapColumns, geometry] = await Promise.all([
    gap ? loadGapColumns(gap, h3Indexes) : new Map<string, Float32Array>(),
    coarseGeometryOffMainThread(h3Indexes)
  ]);
  return {
    length: table.numRows,
    indices: Uint32Array.from({ length: table.numRows }, (_, index) => index),
    h3Indexes,
    geometry,
    metric: (prefix, name, index) => {
      const key = `${prefix}_${name}`;
      const gapColumn = gapColumns.get(key);
      return gapColumn ? gapColumn[index] : Number(metricColumns.get(key)?.get(index) ?? 0);
    },
    boundaryCodes: (framework, index) => stringList(boundaryColumns.get(framework)?.get(index))
  };
}

/**
 * Fill the HTTP cache with the map's data files without decoding them, so idle
 * warming on other pages costs bandwidth but no JS heap. The hashed snapshots are
 * served immutable, so `preloadMapBundle` later reads them from cache.
 */
export async function prefetchMapData(): Promise<void> {
  const metadata = await getMapMetadata();
  const urls = [
    metadata.coarse_snapshot && resolveSnapshotUrl(metadata.coarse_snapshot.url),
    metadata.gap && resolveSnapshotUrl(metadata.gap.res3.url),
    '/data/boundaries/admin0.geojson'
  ].filter((url): url is string => Boolean(url));
  await Promise.all(
    urls.map(async (url) => {
      const response = await fetch(url, { priority: 'low' });
      // Reading the body completes the cache entry; the bytes are then dropped.
      if (response.ok) await response.blob();
    })
  );
}

export function preloadMapBundle(): Promise<MapBundle> {
  if (!bundlePromise) {
    bundlePromise = getMapMetadata()
      .then(async (metadata) => {
        const [coarseSnapshot, staticBasemap] = await Promise.all([
          metadata.coarse_snapshot
            ? loadCoarseSnapshot(metadata.coarse_snapshot, metadata.gap)
            : Promise.resolve(null),
          loadStaticBasemap()
        ]);
        return { metadata, coarseSnapshot, staticBasemap };
      })
      .catch((reason) => {
        bundlePromise = null;
        throw reason;
      });
  }
  return bundlePromise;
}
