import { cellToBoundary } from 'h3-js';

/**
 * Pre-tessellated res3 cell polygons in deck.gl's binary SolidPolygonLayer
 * layout. Building these on the main thread (H3 boundaries plus earcut) cost
 * ~250 ms per map open; the worker builds them once while the map warms up.
 *
 * Each ring is closed (first vertex repeated), counter-clockwise as H3 returns
 * GeoJSON boundaries, and its longitudes are continuous around the first
 * vertex, matching deck's own high-precision H3HexagonLayer.
 */
export type CoarseGeometry = {
  /** Interleaved [lng, lat] vertices. */
  positions: Float64Array;
  /** Vertex offset of each cell's ring, plus a final end offset. */
  startIndices: Uint32Array;
  /** Triangle vertex indices for the cell tops. */
  indices: Uint32Array;
};

export function buildCoarseGeometry(h3Indexes: readonly string[]): CoarseGeometry {
  const rings = h3Indexes.map((h3Index) => cellToBoundary(h3Index, true));
  const vertexCount = rings.reduce((total, ring) => total + ring.length, 0);
  // A closed ring of n vertices has n - 1 distinct corners and n - 3 fan triangles.
  const triangleCount = rings.reduce((total, ring) => total + Math.max(0, ring.length - 3), 0);
  const positions = new Float64Array(vertexCount * 2);
  const startIndices = new Uint32Array(rings.length + 1);
  const indices = new Uint32Array(triangleCount * 3);
  let vertex = 0;
  let index = 0;
  rings.forEach((ring, cell) => {
    startIndices[cell] = vertex;
    const referenceLng = ring[0][0];
    for (const [lng, lat] of ring) {
      const delta = lng - referenceLng;
      positions[vertex * 2] = delta > 180 ? lng - 360 : delta < -180 ? lng + 360 : lng;
      positions[vertex * 2 + 1] = lat;
      vertex += 1;
    }
    // H3 cells are convex, so a fan from the first corner tessellates them.
    const first = startIndices[cell];
    for (let corner = 1; corner < ring.length - 2; corner += 1) {
      indices[index++] = first;
      indices[index++] = first + corner;
      indices[index++] = first + corner + 1;
    }
  });
  startIndices[rings.length] = vertex;
  return { positions, startIndices, indices };
}
