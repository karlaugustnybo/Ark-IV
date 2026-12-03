import { derived, writable } from 'svelte/store';
import type { operations } from '#lib/api/schema.d.ts';
import { coverageProfile, membershipSource } from '#lib/map/coverageProfile.ts';

export const defaultWeights = {
  cr: 4,
  en: 3,
  vu: 2,
  nt: 1,
  dd: 2,
  lc: 0.1,
  sp: 2,
  gen: 3,
  fam: 4,
  gdd: 4,
  samp: 0
};

export type WeightKey = keyof typeof defaultWeights;
export const weights = writable({ ...defaultWeights });

export function resetWeights() {
  weights.set({ ...defaultWeights });
}

/**
 * How priority is scored, on both the map and the species table:
 * - `branch` ("Phylogenetic gap", the default): EDGE2 extinction probability ×
 *   unsequenced branch length (Myr). By default each species takes its fair
 *   share of the uncovered branches above it (`expected-loss-share`), the term
 *   the map sums per cell (`ark_pipeline.matrix.gap`). With `sequencingGain`
 *   the table ranks the marginal gap instead, what sequencing only that species
 *   would recover: `expected-loss-upper` with `includeWithheld` (withheld
 *   species at their upper bound), otherwise `expected-loss`.
 * - `buckets` ("Custom weights"): IUCN weight × GoaT DNA-bucket weight.
 */
export type DnaMeasure = 'buckets' | 'branch';
export type ScoreMode = NonNullable<
  NonNullable<operations['getSpecies']['parameters']['query']>['score']
>;

export const dnaMeasure = writable<DnaMeasure>('branch');
export const sequencingGain = writable(false);
export const includeWithheld = writable(true);
/**
 * Range-rarity weighting: each species' score ÷ its global count of mapped
 * resolution-7 cells. Point-only ranges (mapped only from point records)
 * undercount cells, so they stay unscored; the table can include them with
 * `includePointOnly`. Under the GBIF-only source every range is point-only,
 * so rarity is unavailable there.
 */
export const rangeRarity = writable(false);
export const includePointOnly = writable(false);
export const rangeRarityAvailable = membershipSource(coverageProfile) !== 'gbif';
/** Whether rarity applies: chosen, and possible under the current source. */
export const rangeRarityActive = derived(rangeRarity, (rarity) => rarity && rangeRarityAvailable);
export const scoreMode = derived(
  [dnaMeasure, sequencingGain, includeWithheld],
  ([measure, gain, withheld]): ScoreMode =>
    measure === 'buckets'
      ? 'buckets'
      : !gain
        ? 'expected-loss-share'
        : withheld
          ? 'expected-loss-upper'
          : 'expected-loss'
);

/** Set by the map once its metadata shows whether the gap layer is served. */
export const gapLayerAvailable = writable(false);
/** What colours map cells: a gap layer column, or the custom bucket weights. */
export type MapScore = 'gap' | 'gap_rr' | 'custom';
export const mapScore = derived(
  [dnaMeasure, rangeRarityActive, gapLayerAvailable],
  ([measure, rarity, available]): MapScore =>
    measure === 'buckets' || !available ? 'custom' : rarity ? 'gap_rr' : 'gap'
);
