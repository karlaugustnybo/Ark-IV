import { buildCoarseGeometry } from './coarseGeometry';

self.onmessage = (event: MessageEvent<string[]>) => {
  const geometry = buildCoarseGeometry(event.data);
  self.postMessage(geometry, {
    transfer: [geometry.positions.buffer, geometry.startIndices.buffer, geometry.indices.buffer]
  });
};
