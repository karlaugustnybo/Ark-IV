<script lang="ts">
  import Scale from 'lucide-svelte/icons/scale';
  import WeightControls from './WeightControls.svelte';
  import {
    dnaMeasure,
    gapLayerAvailable,
    includePointOnly,
    includeWithheld,
    mapScore,
    rangeRarity,
    rangeRarityAvailable,
    sequencingGain,
    type DnaMeasure
  } from '#lib/stores/weights.ts';

  // One score choice drives the map and the table. The map colours cells from
  // its gap layer, or from bucket counts when "Custom weights" is chosen or
  // the dataset has no gap layer; explanations live in hover/focus tooltips
  // and on the methodology page.
  let { map = false }: { map?: boolean } = $props();
  const id = $props.id();

  const iucn = [
    { key: 'cr' as const, label: 'Critically Endangered' },
    { key: 'en' as const, label: 'Endangered' },
    { key: 'vu' as const, label: 'Vulnerable' },
    { key: 'nt' as const, label: 'Near Threatened' },
    { key: 'dd' as const, label: 'Data Deficient' },
    { key: 'lc' as const, label: 'Least Concern', step: 0.1 }
  ];
  const dna = [
    { key: 'gdd' as const, label: 'GoaT Data Deficient' },
    { key: 'sp' as const, label: 'Missing Species DNA' },
    { key: 'gen' as const, label: 'Missing Genus DNA' },
    { key: 'fam' as const, label: 'Missing Family DNA' },
    { key: 'samp' as const, label: 'Already Sampled', step: 0.1 }
  ];

  const gapUnavailable = $derived(map && !$gapLayerAvailable);
  const measures = $derived<Array<[DnaMeasure, string, string]>>([
    [
      'branch',
      'Phylogenetic gap',
      gapUnavailable
        ? 'This dataset has no phylogenetic gap layer yet.'
        : map
          ? 'Extinction probability × unsequenced evolutionary history (Myr), shared fairly between species on a branch. Upper bound.'
          : 'Extinction probability × unsequenced evolutionary history (Myr). Species without a safe tree placement stay unscored.'
    ],
    ['buckets', 'Custom weights', 'Your weights for IUCN category × missing DNA level.']
  ]);
  // The map falls back to custom weights when it has no gap layer.
  const active = $derived<DnaMeasure>(map && $mapScore === 'custom' ? 'buckets' : $dnaMeasure);
  const branch = $derived(active === 'branch');
  const tips = {
    gain: 'Rank by what sequencing only this species would recover: its whole uncovered branch, so sister species each claim a shared stem. Off: each species’ fair share, as on the map.',
    withheld:
      'Placed on the tree, but their genome records could not be safely matched or a sequenced relative is missing. Included at an upper bound.',
    rarity:
      'Divides each species’ score by its number of mapped cells, so small ranges rank higher. Point-only species are left out.',
    pointOnly:
      'Species mapped only from point records, which make ranges look smaller than they are.'
  };
</script>

{#snippet pill(
  name: string,
  label: string,
  tip: string,
  pressed: boolean,
  toggle: () => void,
  disabled = false
)}
  <span class="tip-anchor">
    <button
      type="button"
      class:active={pressed}
      aria-pressed={pressed}
      aria-describedby={`${id}-${name}`}
      {disabled}
      onclick={toggle}>{label}</button
    >
    <span id={`${id}-${name}`} class="tip" role="tooltip">{tip}</span>
  </span>
{/snippet}

<fieldset class={['scoring-controls', { 'is-map': map }]}>
  <legend class="facet-legend"><Scale size={14} strokeWidth={1.7} />Priority score</legend>
  <div class="scoring-pills">
    <div class="pill-group" role="group" aria-label="Score">
      {#each measures as [value, label, tip] (value)}
        {@render pill(
          value,
          label,
          tip,
          active === value,
          () => dnaMeasure.set(value),
          value === 'branch' && gapUnavailable
        )}
      {/each}
    </div>
    {#if branch && !map}
      <div class="pill-group" role="group" aria-label="Phylogenetic gap measure">
        {@render pill('gain', 'Sequencing gain', tips.gain, $sequencingGain, () =>
          sequencingGain.update((value) => !value)
        )}
        {#if $sequencingGain}
          {@render pill(
            'withheld',
            'Include withheld species',
            tips.withheld,
            $includeWithheld,
            () => includeWithheld.update((value) => !value)
          )}
        {/if}
      </div>
    {/if}
    {#if rangeRarityAvailable && (branch || !map)}
      <div class="pill-group" role="group" aria-label="Range rarity">
        {@render pill('rarity', 'Range rarity', tips.rarity, $rangeRarity, () =>
          rangeRarity.update((value) => !value)
        )}
        {#if $rangeRarity && !map}
          {@render pill(
            'point-only',
            'Include point-only species',
            tips.pointOnly,
            $includePointOnly,
            () => includePointOnly.update((value) => !value)
          )}
        {/if}
      </div>
    {/if}
  </div>
  {#if !branch}
    <div class="weight-menus">
      <WeightControls title="IUCN Category Weights" controls={iucn} />
      <WeightControls title={map ? 'DNA & Coverage Weights' : 'DNA Weights'} controls={dna} />
    </div>
  {/if}
</fieldset>

<style>
  .scoring-controls {
    min-width: 0;
    margin: 0;
    padding: 0;
    border: 0;
    font-family: var(--font-sans);
    text-align: left;
  }
  .scoring-pills {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.4rem 1rem;
    margin-top: 0.5rem;
  }
  .pill-group {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.4rem;
  }
  .tip-anchor {
    position: relative;
    display: inline-flex;
  }
  .pill-group button {
    min-height: 1.8rem;
    padding: 0.38rem 0.68rem;
    border: 1px solid transparent;
    border-radius: 999px;
    background: var(--color-gray-200);
    color: var(--color-gray-700);
    font-size: 0.67rem;
    font-weight: 650;
    line-height: 1;
    opacity: 0.68;
    transition:
      opacity 120ms ease,
      border-color 120ms ease,
      transform 120ms ease;
  }
  .pill-group button:hover:not(:disabled) {
    opacity: 1;
    transform: translateY(-1px);
  }
  .pill-group button.active {
    border-color: currentColor;
    background: #e4eee7;
    color: #315d47;
    opacity: 1;
  }
  .pill-group button:disabled {
    opacity: 0.4;
    cursor: not-allowed;
  }
  .pill-group button:focus-visible {
    outline: 2px solid var(--color-primary-green);
    outline-offset: 2px;
  }
  /* The parameter-tooltip pattern from MapOptions, anchored under the pill's left edge on wide tables. */
  .tip {
    position: absolute;
    z-index: 30;
    top: calc(100% + 0.35rem);
    left: 0;
    width: 13rem;
    padding: 0.55rem 0.65rem;
    border-radius: var(--border-radius-base);
    background: var(--color-gray-700);
    color: var(--color-light-cream);
    font-size: 0.6875rem;
    font-weight: 400;
    line-height: 1.5;
    visibility: hidden;
    opacity: 0;
    pointer-events: none;
  }
  .tip-anchor:hover .tip,
  .tip-anchor:focus-within .tip {
    visibility: visible;
    opacity: 1;
  }
  /* In the narrow map sidebar and on phones a pill near the right edge would
     push its tooltip out of view, so tooltips span the pill block instead. */
  .is-map .scoring-pills {
    position: relative;
  }
  .is-map .tip-anchor {
    position: static;
  }
  .is-map .tip {
    right: 0;
    width: auto;
  }
  @media (max-width: 40rem) {
    .scoring-pills {
      position: relative;
    }
    .tip-anchor {
      position: static;
    }
    .tip {
      right: 0;
      width: auto;
    }
  }
  .weight-menus {
    display: grid;
    gap: 0.5rem;
    margin-top: 0.6rem;
  }
  .weight-menus :global(.sliders-dropdown) {
    margin: 0;
  }
  @media (prefers-reduced-motion: reduce) {
    .pill-group button {
      transition: none;
    }
  }
</style>
