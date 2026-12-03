import { preloadCode } from '$app/navigation';
import { prefetchMapData, preloadMapBundle } from './mapBundle';

/**
 * Start everything the map route needs: its code chunk, MapLibre's workers and
 * the shared res3 bundle. Map links navigate immediately and the page shows its own loading
 * state, so warming only shortens that state; it never delays the click.
 */
export function warmMap(): void {
  void preloadCode('/map').catch(() => {});
  void import('./mapLibreRuntime').then(({ prewarmMapLibre }) => prewarmMapLibre()).catch(() => {});
  void preloadMapBundle().catch(() => {});
}

function prefetchMap(): void {
  void preloadCode('/map').catch(() => {});
  void prefetchMapData().catch(() => {});
}

/**
 * Once the current page is idle, fetch the map's code and data into the HTTP cache,
 * except on slow or save-data connections. Decoding (~150 MB of heap) waits for
 * map intent, so pages that never open the map stay light.
 */
export function warmMapInIdleTime(): () => void {
  const connection = (
    navigator as Navigator & {
      connection?: { saveData?: boolean; effectiveType?: string };
    }
  ).connection;
  if (connection?.saveData || connection?.effectiveType === '2g') return () => {};
  if ('requestIdleCallback' in window) {
    const id = window.requestIdleCallback(prefetchMap, { timeout: 1_500 });
    return () => window.cancelIdleCallback(id);
  }
  const id = globalThis.setTimeout(prefetchMap, 400);
  return () => globalThis.clearTimeout(id);
}
