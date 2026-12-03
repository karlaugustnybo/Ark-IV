import { defineEnvVars } from '@sveltejs/kit/env';

// Build-time public URLs, inlined into the static bundle and read through
// `$app/env/public`. An empty API base URL means same-origin requests.
const publicUrl = (description: string) => ({ public: true, static: true, description });

export const variables = defineEnvVars({
  PUBLIC_API_BASE_URL: publicUrl('API origin; empty for same-origin requests.'),
  PUBLIC_TILE_URL: publicUrl('Priority PMTiles archive URL.'),
  PUBLIC_MAP_METADATA_URL: publicUrl('Map metadata JSON URL.'),
  PUBLIC_BASEMAP_URL: publicUrl('Vector basemap source URL.')
});
