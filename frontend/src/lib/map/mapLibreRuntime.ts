import { prewarm, setWorkerUrl } from 'maplibre-gl';
import workerUrl from 'maplibre-gl/dist/maplibre-gl-worker.mjs?url';

// MapLibre 6 looks for its worker beside its own module, which a bundled build
// does not emit; point it at the copy Vite ships as an asset. Importing this
// module is enough to configure every map.
setWorkerUrl(workerUrl);

/** Start MapLibre's worker pool before the first map exists. */
export function prewarmMapLibre(): void {
  prewarm();
}
