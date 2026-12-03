<script module lang="ts">
  // Instances share output stores; only the newest request may publish them.
  let requestOwner: symbol | null = null;
</script>

<script lang="ts">
  import { ignoresWindowShortcut } from '#lib/map/keyboardShortcuts.ts';
  import { onDestroy, tick } from 'svelte';
  import { api, type CellDetailsResponse, type CellSpeciesRow } from '#lib/api/client.ts';
  import SpeciesDataTable from '#lib/components/SpeciesDataTable.svelte';
  import { dnaStatus, type SpeciesSortKey, type SpeciesTableRow } from '#lib/species-table.ts';
  import {
    cellDetails,
    cellLoading,
    habitatSystem,
    resolution,
    selectedH3,
    selectedH3Resolution
  } from '#lib/stores/map.ts';
  import { mapScore, weights, type MapScore, type WeightKey } from '#lib/stores/weights.ts';
  import { knowledgeLimitsText, occupancyCaveatText } from '#lib/map/cellCaveats.ts';

  type ScoredSpecies = CellSpeciesRow & SpeciesTableRow & { threat: number; dna: number };
  type BoundaryMembership = NonNullable<CellDetailsResponse['boundaries']>[number];
  type BoundaryGroup = {
    framework: string;
    label: string;
    memberships: BoundaryMembership[];
  };

  const locationFrameworks = [
    { framework: 'admin0', label: 'Country / territory' },
    { framework: 'admin1', label: 'State / region / province' },
    { framework: 'municipality', label: 'Municipality / local area' },
    { framework: 'conservation_framework', label: 'Conservation framework' }
  ];
  const hiddenLocationFrameworks = new Set(['eez']);

  let panel: HTMLElement;
  let page = 1;
  let sort: SpeciesSortKey = 'priority';
  let order: 'asc' | 'desc' = 'desc';
  let lastRequestKey = '';
  let error = '';
  let cellSearch = '';
  let redlistFilters: string[] = [];
  const redlistOptions = [
    ['Critically Endangered', 'CR'],
    ['Endangered', 'EN'],
    ['Vulnerable', 'VU'],
    ['Near Threatened', 'NT'],
    ['Data Deficient', 'DD'],
    ['Least Concern', 'LC'],
    ['Other', 'Other']
  ] as const;
  const currentCategories = new Set<string>(redlistOptions.slice(0, -1).map(([name]) => name));
  // Matches the table's "Other": not assessed, extinct, extinct in the wild, legacy Lower Risk.
  const redlistBucket = (category: string) =>
    currentCategories.has(category) ? category : 'Other';
  let dnaFilters: string[] = [];
  const dnaOptions = [
    'GoaT Data Deficient',
    'Missing Family',
    'Missing Genus',
    'Missing Species',
    'Sampled'
  ];
  const statFields = [
    ['Total species', 'total'],
    ['Critically Endangered', 'CR'],
    ['Endangered', 'EN'],
    ['Vulnerable', 'VU'],
    ['Near Threatened', 'NT'],
    ['Data Deficient', 'DD'],
    ['Least Concern', 'LC'],
    ['Missing species DNA', 'missing_species_dna'],
    ['Missing genus DNA', 'missing_genus_dna'],
    ['Missing family DNA', 'missing_family_dna'],
    ['GoaT data deficient', 'goat_data_deficient']
  ] as const satisfies readonly (readonly [
    string,
    keyof NonNullable<CellDetailsResponse['stats']>
  ])[];
  let perPage = 10;
  const owner = Symbol();
  let disposed = false;
  let copyGeneration = 0;
  let cellAbortController: AbortController | null = null;
  let copyState: '' | 'copied' | 'failed' = '';
  let copyResetTimer: ReturnType<typeof setTimeout> | null = null;

  const statusRanks: Record<string, number> = {
    'Critically Endangered': 1,
    Endangered: 2,
    Vulnerable: 3,
    'Near Threatened': 4,
    'Data Deficient': 5,
    'Least Concern': 6,
    'Not Assessed': 7
  };
  const dnaRanks: Record<string, number> = {
    'Missing Family': 1,
    'GoaT Data Deficient': 2,
    'Missing Genus': 3,
    'Missing Species': 4,
    Sampled: 5
  };

  // Categories outside these maps score 0 threat (unassessed/extinct) or the "sampled" DNA weight.
  const threatWeightKeys: Partial<Record<string, WeightKey>> = {
    'Critically Endangered': 'cr',
    Endangered: 'en',
    Vulnerable: 'vu',
    'Near Threatened': 'nt',
    'Data Deficient': 'dd',
    'Least Concern': 'lc'
  };
  const dnaWeightKeys: Partial<Record<string, WeightKey>> = {
    'GoaT Data Deficient': 'gdd',
    'Missing Family': 'fam',
    'Missing Genus': 'gen',
    'Missing Species': 'sp'
  };

  /**
   * The species' share of the cell's map colour: its term in the gap layer
   * (÷ mapped cells under range rarity, unscored for point-only ranges), or
   * the custom threat × DNA weights. So the list ranks what colours the cell.
   */
  function gapPriority(species: CellSpeciesRow, score: MapScore): number | null {
    const gap = species.gap_contribution_myr ?? null;
    if (score === 'gap' || gap === null) return gap;
    const cells = species.range_cells ?? 0;
    return species.range_point_only || cells <= 0 ? null : gap / cells;
  }

  function enrich(
    species: CellSpeciesRow,
    currentWeights: Record<WeightKey, number>,
    score: MapScore
  ): ScoredSpecies {
    const threatKey = threatWeightKeys[species.redlist_category];
    const threat = threatKey ? currentWeights[threatKey] : 0;
    const dna = currentWeights[dnaWeightKeys[species.dna_level] ?? 'samp'];
    const custom = score === 'custom';
    const dnaLabel =
      species.dna_level === 'Sampled'
        ? 'Already Sampled'
        : custom
          ? `${species.dna_level} (${dna})`
          : species.dna_level;
    const priority = custom ? threat * dna : gapPriority(species, score);
    return {
      ...species,
      threat,
      dna,
      dnaLabel,
      dnaStatus: dnaStatus(species.dna_level),
      priority,
      priority_note:
        priority === null && species.gap_contribution_myr != null
          ? 'Range rarity leaves out point-only and unmapped ranges'
          : undefined
    };
  }

  function compare(
    a: ScoredSpecies,
    b: ScoredSpecies,
    activeSort: SpeciesSortKey,
    activeOrder: 'asc' | 'desc'
  ): number {
    let result = 0;
    if (activeSort === 'species_name' || activeSort === 'family')
      result = a[activeSort].localeCompare(b[activeSort]);
    else if (activeSort === 'redlist_category')
      result = (statusRanks[a.redlist_category] ?? 7) - (statusRanks[b.redlist_category] ?? 7);
    else if (activeSort === 'dna_level') result = a.dna - b.dna;
    else if (a.priority === null || b.priority === null) {
      // Unscored rows stay last in either direction, as in the species table.
      if (a.priority !== b.priority) return a.priority === null ? 1 : -1;
    } else result = a.priority - b.priority;
    if (result) return activeOrder === 'asc' ? result : -result;
    if (activeSort === 'priority') {
      result = (statusRanks[a.redlist_category] ?? 7) - (statusRanks[b.redlist_category] ?? 7);
      if (!result) result = (dnaRanks[a.dna_level] ?? 5) - (dnaRanks[b.dna_level] ?? 5);
    } else if (activeSort === 'dna_level')
      result = (dnaRanks[a.dna_level] ?? 5) - (dnaRanks[b.dna_level] ?? 5);
    return result || a.species_name.localeCompare(b.species_name);
  }

  $: scored = ($cellDetails?.species ?? [])
    .map((species) => enrich(species, $weights, $mapScore))
    .filter((species) => {
      const query = cellSearch.trim().toLocaleLowerCase();
      return (
        (!query ||
          `${species.species_name} ${species.family}`.toLocaleLowerCase().includes(query)) &&
        (!redlistFilters.length ||
          redlistFilters.includes(redlistBucket(species.redlist_category))) &&
        (!dnaFilters.length || dnaFilters.includes(species.dna_level))
      );
    })
    .sort((a, b) => compare(a, b, sort, order));
  $: pages = Math.max(1, Math.ceil(scored.length / perPage));
  $: if (page > pages) page = pages;
  $: visible = scored.slice((page - 1) * perPage, page * perPage);
  $: displayResolution = $cellDetails?.resolution ?? cellResolution;
  $: knowledgeLimits = knowledgeLimitsText({
    total: $cellDetails?.stats?.total ?? 0,
    dd: $cellDetails?.stats?.DD ?? 0,
    ms: $cellDetails?.stats?.missing_species_dna ?? 0,
    mg: $cellDetails?.stats?.missing_genus_dna ?? 0,
    mf: $cellDetails?.stats?.missing_family_dna ?? 0,
    gdd: $cellDetails?.stats?.goat_data_deficient ?? 0
  });
  $: boundaryGroups = (() => {
    const memberships = $cellDetails?.boundaries ?? [];
    const known = locationFrameworks.map(({ framework, label }) => ({
      framework,
      label,
      memberships: memberships.filter((item) => item.framework === framework)
    }));
    const knownIds = new Set(locationFrameworks.map((item) => item.framework));
    const additional = memberships.reduce<BoundaryGroup[]>((groups, item) => {
      if (knownIds.has(item.framework) || hiddenLocationFrameworks.has(item.framework))
        return groups;
      const existing = groups.find((group) => group.framework === item.framework);
      if (existing) existing.memberships.push(item);
      else
        groups.push({ framework: item.framework, label: item.framework_name, memberships: [item] });
      return groups;
    }, []);
    return [...known, ...additional];
  })();

  async function load(h3: string, activeResolution: number, activeSystem: string) {
    cellAbortController?.abort();
    const controller = new AbortController();
    cellAbortController = controller;
    requestOwner = owner;
    cellLoading.set(true);
    error = '';
    try {
      const details = await api.cell(
        h3,
        new URLSearchParams({ resolution: String(activeResolution), system: activeSystem }),
        controller.signal
      );
      if (disposed || controller.signal.aborted || requestOwner !== owner) return;
      cellDetails.set(details);
      page = 1;
      await tick();
      panel?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    } catch (reason) {
      if (disposed || controller.signal.aborted || requestOwner !== owner) return;
      error = reason instanceof Error ? reason.message : 'Failed to load cell.';
    } finally {
      if (cellAbortController === controller && requestOwner === owner) {
        cellAbortController = null;
        cellLoading.set(false);
      }
    }
  }

  $: cellResolution = $selectedH3Resolution ?? $resolution;
  $: requestKey = $selectedH3 ? `${$selectedH3}:${cellResolution}:${$habitatSystem}` : '';
  $: if (requestKey && requestKey !== lastRequestKey && $selectedH3) {
    lastRequestKey = requestKey;
    resetCopy();
    load($selectedH3, cellResolution, $habitatSystem);
  }
  $: if (!requestKey && cellAbortController) {
    cellAbortController.abort();
    cellAbortController = null;
    cellLoading.set(false);
  }

  function changeSort(next: SpeciesSortKey) {
    if (sort === next) order = order === 'asc' ? 'desc' : 'asc';
    else {
      sort = next;
      order =
        next === 'species_name' || next === 'family' || next === 'redlist_category'
          ? 'asc'
          : 'desc';
    }
    page = 1;
  }

  function resetCopy() {
    copyGeneration += 1;
    copyState = '';
    if (copyResetTimer) clearTimeout(copyResetTimer);
    copyResetTimer = null;
  }

  function close() {
    cellAbortController?.abort();
    cellAbortController = null;
    resetCopy();
    cellLoading.set(false);
    lastRequestKey = '';
    selectedH3.set(null);
    selectedH3Resolution.set(null);
    cellDetails.set(null);
  }

  async function copyCellId() {
    if (!$selectedH3) return;
    const generation = ++copyGeneration;
    try {
      await navigator.clipboard.writeText($selectedH3);
      if (disposed || generation !== copyGeneration) return;
      copyState = 'copied';
    } catch {
      if (disposed || generation !== copyGeneration) return;
      copyState = 'failed';
    }
    if (copyResetTimer) clearTimeout(copyResetTimer);
    copyResetTimer = setTimeout(() => {
      copyState = '';
      copyResetTimer = null;
    }, 1800);
  }

  const toggled = (values: string[], value: string) =>
    values.includes(value) ? values.filter((item) => item !== value) : [...values, value];

  function toggleFilter(kind: 'redlist' | 'dna', value: string) {
    if (kind === 'redlist') redlistFilters = toggled(redlistFilters, value);
    else dnaFilters = toggled(dnaFilters, value);
    page = 1;
  }

  function keydown(event: KeyboardEvent) {
    if (!$selectedH3 || ignoresWindowShortcut(event)) return;
    if (event.key === 'ArrowLeft' && page > 1) page -= 1;
    if (event.key === 'ArrowRight' && page < pages) page += 1;
  }
  onDestroy(() => {
    disposed = true;
    resetCopy();
    cellAbortController?.abort();
    cellAbortController = null;
    if (requestOwner === owner) {
      requestOwner = null;
      cellLoading.set(false);
    }
  });
</script>

<svelte:window on:keydown={keydown} />

<section bind:this={panel} class:js-hidden={!$selectedH3} class="cell-details" aria-live="polite">
  <div class="cell-details-header">
    <h2>
      <span>Cell</span>
      <button
        type="button"
        class="cell-id-copy"
        on:click={copyCellId}
        aria-label={`${copyState === 'copied' ? 'Copied' : 'Copy'} cell ID ${$selectedH3}`}
        title="Copy cell ID"
      >
        <code>{$selectedH3}</code>
        <small aria-live="polite"
          >{copyState === 'copied' ? 'Copied' : copyState === 'failed' ? 'Failed' : 'Copy'}</small
        >
      </button>
      <small class="cell-resolution-badge">Resolution {displayResolution}</small>
    </h2>
    <button type="button" class="cell-close" on:click={close}>Close</button>
  </div>
  {#if $cellLoading}
    <span class="cell-loading">Loading…</span>
  {:else if error}
    <span class="cell-loading">{error}</span>
  {:else if $cellDetails}
    <section class="cell-context" aria-label="Cell location and boundary intersections">
      <dl class="cell-boundaries" aria-label="Cell location and all boundary intersections">
        {#each boundaryGroups as group}
          <div class="cell-boundary-group">
            <dt>
              {group.label}{#if group.memberships.length > 1}
                <span>{group.memberships.length}</span>{/if}
            </dt>
            <dd>
              {#if group.memberships.length}
                {#each group.memberships as membership, index}
                  {#if index}<span class="boundary-separator" aria-hidden="true">, </span>{/if}
                  <span
                    class="boundary-membership"
                    title={`${membership.framework_name}: ${membership.code}`}
                    >{membership.name}</span
                  >
                {/each}
              {:else}
                <span class="cell-boundary-none">No intersection</span>
              {/if}
            </dd>
          </div>
        {/each}
      </dl>
    </section>
    {#if $cellDetails.species_data_unavailable}
      <p role="status">
        Species records for this fine cell are unavailable. Aggregate map scores remain available.
      </p>
    {:else}
      <div class="cell-stats">
        {#each statFields as [label, key] (key)}
          <div class="stat-card">
            <span class="stat-value">{$cellDetails.stats?.[key] ?? 0}</span><span class="stat-label"
              >{label}</span
            >
          </div>
        {/each}
      </div>
      <aside class="cell-knowledge" aria-label="Cell knowledge limits and occupancy caveat">
        <h3>Knowledge limits</h3>
        <p class="cell-knowledge-shares">{knowledgeLimits}</p>
        <p class="cell-knowledge-note">{occupancyCaveatText(displayResolution)}</p>
      </aside>
      <div class="cell-table-filters">
        <label
          ><span class="sr-only">Filter species in this cell</span><input
            type="search"
            bind:value={cellSearch}
            placeholder="Filter this cell by species or family"
          /></label
        >
        <div class="cell-filter-row">
          <span>IUCN</span>{#each redlistOptions as option}<button
              type="button"
              title={option[0] === 'Other'
                ? 'Not assessed, extinct, extinct in the wild, or a legacy Lower Risk category'
                : option[0]}
              aria-pressed={redlistFilters.includes(option[0])}
              class:active={redlistFilters.includes(option[0])}
              on:click={() => toggleFilter('redlist', option[0])}>{option[1]}</button
            >{/each}
        </div>
        <div class="cell-filter-row">
          <span>DNA</span>{#each dnaOptions as option}<button
              type="button"
              aria-pressed={dnaFilters.includes(option)}
              class:active={dnaFilters.includes(option)}
              on:click={() => toggleFilter('dna', option)}>{option}</button
            >{/each}
        </div>
        <label class="page-size"
          >Rows <select bind:value={perPage} on:change={() => (page = 1)}
            ><option value={10}>10</option><option value={25}>25</option><option value={50}
              >50</option
            ></select
          ></label
        >
      </div>
      <SpeciesDataTable
        rows={visible}
        {sort}
        {order}
        loading={$cellLoading}
        onSort={changeSort}
        emptyMessage={cellSearch.trim() || redlistFilters.length || dnaFilters.length
          ? 'No species match these filters.'
          : 'No species records for this cell.'}
      />
      <div class="pagination" id="cell-pagination">
        <span class="page-info"
          ><strong>{scored.length.toLocaleString()}</strong> of {(
            $cellDetails.species ?? []
          ).length.toLocaleString()} species · Page {page} of {pages}</span
        >
        <div class="pagination-buttons">
          <button class="btn-secondary" disabled={page === 1} on:click={() => page--}
            >Previous</button
          ><button class="btn-secondary" disabled={page === pages} on:click={() => page++}
            >Next</button
          >
        </div>
      </div>
    {/if}
  {/if}
</section>

<style>
  .cell-details-header h2 {
    display: flex;
    align-items: baseline;
    flex-wrap: wrap;
    gap: 0.35rem 0.6rem;
  }
  .cell-details-header h2 span {
    font-size: 0.72em;
  }
  .cell-id-copy {
    display: inline-flex;
    align-items: baseline;
    gap: 0.38rem;
    padding: 0.18rem 0.35rem;
    border: 1px solid transparent;
    border-radius: 0.3rem;
    background: transparent;
    color: var(--color-accent-brown);
    cursor: pointer;
    transition:
      background-color 140ms ease,
      border-color 140ms ease;
  }
  .cell-id-copy:hover {
    border-color: var(--color-gray-200);
    background: var(--color-primary-green-5);
  }
  .cell-id-copy:focus-visible {
    outline: 2px solid var(--color-primary-green);
    outline-offset: 2px;
  }
  .cell-id-copy code {
    font-size: 0.9rem;
    font-weight: 600;
    letter-spacing: 0.015em;
  }
  .cell-id-copy small {
    color: var(--color-gray-500);
    font-family: var(--font-sans);
    font-size: 0.52rem;
    font-weight: 750;
    letter-spacing: 0.05em;
    text-transform: uppercase;
  }
  .cell-resolution-badge {
    padding: 0.18rem 0.4rem;
    border: 1px solid var(--color-gray-200);
    border-radius: 999px;
    background: var(--color-primary-green-5);
    color: var(--color-gray-600);
    font-family: var(--font-sans);
    font-size: 0.58rem;
    font-weight: 750;
    letter-spacing: 0.035em;
    white-space: nowrap;
  }
  .cell-context {
    margin: 0 0 0.85rem;
    padding: 0.58rem 0.72rem;
    border: 1px solid var(--color-gray-200);
    border-radius: var(--border-radius-base);
    background: color-mix(in srgb, var(--color-primary-green-5) 55%, var(--color-light-cream));
    font-family: var(--font-sans);
    text-align: left;
  }
  .cell-boundary-group dt {
    color: var(--color-gray-500);
    font-size: 0.61rem;
    font-weight: 750;
    letter-spacing: 0.07em;
    line-height: 1.3;
    text-transform: uppercase;
  }
  .cell-boundaries {
    display: grid;
    grid-template-columns: max-content minmax(0, 1fr);
    gap: 0.2rem 1rem;
    max-height: 9rem;
    margin: 0;
    padding-right: 0.3rem;
    overflow-y: auto;
    scrollbar-width: thin;
  }
  /* Groups dissolve into the list's two columns so every label shares one width. */
  .cell-boundary-group {
    display: contents;
  }
  .cell-boundary-group dt {
    padding-top: 0.08rem;
    white-space: nowrap;
  }
  .cell-boundary-group dt span {
    display: inline-grid;
    vertical-align: 0.05rem;
    min-width: 1rem;
    height: 1rem;
    margin-left: 0.18rem;
    place-items: center;
    border-radius: 999px;
    background: var(--color-gray-200);
    color: var(--color-gray-600);
    font-size: 0.55rem;
    letter-spacing: 0;
  }
  .cell-boundary-group dd {
    display: inline;
    margin: 0;
    color: var(--color-gray-800);
    font-size: 0.7rem;
    line-height: 1.3;
  }
  .boundary-membership {
    min-width: 0;
  }
  .boundary-separator {
    color: var(--color-gray-400);
  }
  .cell-boundary-none {
    color: var(--color-gray-500);
    font-style: italic;
  }
  .cell-knowledge {
    display: grid;
    gap: 0.22rem;
    margin: 0 0 0.85rem;
    padding: 0.5rem 0.72rem 0.55rem;
    border: 1px solid var(--color-gray-200);
    border-radius: var(--border-radius-base);
    background: var(--color-cream);
    font-family: var(--font-sans);
  }
  .cell-knowledge h3 {
    margin: 0;
    color: var(--color-gray-600);
    font-size: 0.62rem;
    font-weight: 700;
    letter-spacing: 0.025em;
    text-transform: uppercase;
  }
  .cell-knowledge-shares {
    margin: 0;
    color: var(--color-gray-800);
    font-size: 0.68rem;
    line-height: 1.35;
  }
  .cell-knowledge-note {
    margin: 0;
    color: var(--color-gray-500);
    font-size: 0.62rem;
    font-style: italic;
    line-height: 1.3;
  }
  .cell-table-filters {
    display: grid;
    grid-template-columns: minmax(14rem, 1fr) 1.25fr 1.4fr auto;
    align-items: center;
    gap: 0.75rem;
    margin: 1rem 0 0.75rem;
    padding: 0.75rem;
    border: 1px solid var(--color-gray-200);
    border-radius: var(--border-radius-base);
    background: var(--color-cream);
    font-family: var(--font-sans);
  }
  .cell-table-filters label input {
    width: 100%;
    padding: 0.55rem 0.65rem;
    border: 1px solid var(--color-gray-300);
    border-radius: var(--border-radius-base);
    background: var(--color-light-cream);
    font-size: 0.75rem;
  }
  .cell-filter-row {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.25rem;
  }
  .cell-filter-row > span {
    margin-right: 0.2rem;
    color: var(--color-gray-600);
    font-size: 0.62rem;
    font-weight: 700;
    text-transform: uppercase;
  }
  .cell-filter-row button {
    padding: 0.28rem 0.42rem;
    border: 1px solid var(--color-gray-300);
    border-radius: 999px;
    background: var(--color-light-cream);
    color: var(--color-gray-600);
    font-size: 0.61rem;
  }
  .cell-filter-row button.active {
    border-color: var(--color-primary-green);
    background: var(--color-primary-green-20);
    color: var(--color-accent-brown);
  }
  @media (max-width: 1000px) {
    .cell-table-filters {
      grid-template-columns: 1fr;
    }
  }
  @media (max-width: 640px) {
    .cell-boundaries {
      grid-template-columns: minmax(0, 1fr);
      gap: 0.05rem;
    }
    .cell-boundary-group dd {
      margin-bottom: 0.3rem;
    }
  }
</style>
