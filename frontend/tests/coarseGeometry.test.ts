// Bun supplies this module at test runtime; the frontend production tsconfig
// intentionally does not include Bun's ambient server-side types.
// @ts-expect-error -- available to `bun test`, excluded from the browser bundle
import { describe, expect, test } from 'bun:test';
import { cellToBoundary, getRes0Cells, cellToChildren } from 'h3-js';
import { buildCoarseGeometry } from '../src/lib/map/coarseGeometry';

const res3 = getRes0Cells().flatMap((cell) => cellToChildren(cell, 3));
// Polar cells surround the pole and cannot be unwrapped by any polygon.
const crossesAntimeridian = (cell: string) => {
  const boundary = cellToBoundary(cell, true);
  const lngs = boundary.map(([lng]) => lng);
  return (
    Math.max(...lngs) - Math.min(...lngs) > 180 && boundary.every(([, lat]) => Math.abs(lat) < 80)
  );
};

describe('buildCoarseGeometry', () => {
  test('closes each ring and fans triangles inside it', () => {
    const cells = res3.slice(0, 50);
    const { positions, startIndices, indices } = buildCoarseGeometry(cells);
    expect(startIndices.length).toBe(cells.length + 1);
    expect(startIndices.at(-1)).toBe(positions.length / 2);
    let triangle = 0;
    cells.forEach((_, cell) => {
      const [start, end] = [startIndices[cell], startIndices[cell + 1]];
      expect(positions[start * 2]).toBe(positions[(end - 1) * 2]);
      expect(positions[start * 2 + 1]).toBe(positions[(end - 1) * 2 + 1]);
      for (let corner = 0; corner < end - start - 3; corner += 1, triangle += 1) {
        const vertices = indices.subarray(triangle * 3, triangle * 3 + 3);
        for (const vertex of vertices) {
          expect(vertex).toBeGreaterThanOrEqual(start);
          expect(vertex).toBeLessThan(end - 1);
        }
      }
    });
    expect(triangle * 3).toBe(indices.length);
  });

  test('keeps antimeridian cells continuous instead of spanning the globe', () => {
    const cell = res3.find(crossesAntimeridian);
    expect(cell).toBeDefined();
    const { positions } = buildCoarseGeometry([cell!]);
    const lngs = Array.from(positions.filter((_, index) => index % 2 === 0));
    expect(Math.max(...lngs) - Math.min(...lngs)).toBeLessThan(10);
  });
});
