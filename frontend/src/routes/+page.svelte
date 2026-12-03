<script lang="ts">
  import { onMount } from 'svelte';
  import BadgeQuestionMark from 'lucide-svelte/icons/badge-question-mark';
  import Earth from 'lucide-svelte/icons/earth';
  import Table2 from 'lucide-svelte/icons/table-2';
  import { api, type StatsResponse } from '#lib/api/client.ts';
  import { warmMap } from '#lib/map/mapNavigation.ts';
  import { withCoverageProfile } from '#lib/map/coverageProfile.ts';

  const statDefinitions: { key: keyof StatsResponse; label: string }[] = [
    { key: 'total', label: 'Species' },
    { key: 'critically_endangered', label: 'Critically Endangered' },
    { key: 'needs_dna_sampling', label: 'Needs DNA Sampling' },
    { key: 'res3_cells', label: 'Large H3 Cells' },
    { key: 'res7_cells', label: 'Small H3 Cells' }
  ];
  const numberFormatter = new Intl.NumberFormat();

  let stats: StatsResponse | null = null;
  let error = '';
  let statsGrid: HTMLDivElement;
  let statsAreVisible = false;
  let hasAnimated = false;
  let animationFrame: number | undefined;
  let displayedStats = Object.fromEntries(statDefinitions.map(({ key }) => [key, 0])) as Record<
    keyof StatsResponse,
    number
  >;

  function maybeAnimateStats() {
    if (!stats || !statsAreVisible || hasAnimated) return;
    hasAnimated = true;

    if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
      displayedStats = { ...stats };
      return;
    }

    const targets = stats;
    const startedAt = performance.now();
    const duration = 1400;

    function update(now: number) {
      const progress = Math.min((now - startedAt) / duration, 1);
      const eased = 1 - Math.pow(1 - progress, 4);
      displayedStats = Object.fromEntries(
        statDefinitions.map(({ key }) => [key, Math.round(targets[key] * eased)])
      ) as Record<keyof StatsResponse, number>;

      if (progress < 1) animationFrame = requestAnimationFrame(update);
      else displayedStats = { ...targets };
    }

    animationFrame = requestAnimationFrame(update);
  }

  onMount(() => {
    const observer = new IntersectionObserver(
      ([entry]) => {
        if (!entry.isIntersecting) return;
        statsAreVisible = true;
        observer.disconnect();
        maybeAnimateStats();
      },
      { threshold: 0.1 }
    );
    observer.observe(statsGrid);

    void api
      .stats()
      .then((response) => {
        stats = response;
        maybeAnimateStats();
      })
      .catch((reason: unknown) => {
        error = reason instanceof Error ? reason.message : 'Unable to load statistics';
      });

    return () => {
      observer.disconnect();
      if (animationFrame !== undefined) cancelAnimationFrame(animationFrame);
    };
  });
</script>

{#snippet featureArrow(label: string)}
  <div class="feature-arrow">
    <svg
      class="arrow-icon"
      xmlns="http://www.w3.org/2000/svg"
      width="16"
      height="16"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      stroke-width="1.5"
      stroke-linecap="round"
      stroke-linejoin="round"><path d="M5 12h14" /><path d="m12 5 7 7-7 7" /></svg
    ><span>{label}</span>
  </div>
{/snippet}

<svelte:head><title>Ark-IV</title></svelte:head>

<main class="main-content">
  <div class="homepage-wrapper">
    <header class="homepage-hero">
      <h1>
        <span class="hero-name">Ark-<i>IV</i></span>{' '}<span class="hero-intro"
          >helps prioritise where to sample DNA, directing efforts to preserve at-risk species
          before extinction takes them beyond our reach.</span
        >
      </h1>
      <p class="hero-tagline">Extinction should not mean erasure.</p>
    </header>

    <div class="section-divider"><span>Explore</span></div>

    <div class="feature-grid">
      <a href={withCoverageProfile('/table')} class="feature-card">
        <div class="feature-icon"><Table2 size={24} aria-hidden="true" /></div>
        <h3>Species Table</h3>
        <p>
          Browse, filter, and sort every species in the database. Adjust scoring weights to discover
          which animals need DNA sequencing the most.
        </p>
        {@render featureArrow('Explore the Table')}
      </a>
      <a
        href={withCoverageProfile('/map')}
        class="feature-card"
        onpointerenter={warmMap}
        onfocus={warmMap}
        onpointerdown={warmMap}
      >
        <div class="feature-icon"><Earth size={24} aria-hidden="true" /></div>
        <h3>Interactive Heatmap</h3>
        <p>
          Visualise conservation priorities worldwide. Explore global H3 aggregations and compare
          terrestrial, freshwater, and marine species.
        </p>
        {@render featureArrow('Open the Map')}
      </a>
      <a href={withCoverageProfile('/tutorial')} class="feature-card">
        <div class="feature-icon"><BadgeQuestionMark size={24} aria-hidden="true" /></div>
        <h3>Tutorial</h3>
        <p>
          Learn how to navigate the table and map, understand the weighting system, and build your
          own custom conservation scores.
        </p>
        {@render featureArrow('Read the Tutorial')}
      </a>
    </div>

    <div class="section-divider"><span>At a Glance</span></div>
    {#if error}<p class="error-message">{error}</p>{/if}
    <div class="stats-grid" bind:this={statsGrid}>
      {#each statDefinitions as item}
        <div class="stat-item">
          <div class="stat-number">
            {stats ? numberFormatter.format(displayedStats[item.key]) : '—'}
          </div>
          <div class="stat-label">{item.label}</div>
        </div>
      {/each}
    </div>
  </div>
</main>
