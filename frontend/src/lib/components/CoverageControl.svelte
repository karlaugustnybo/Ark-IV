<script lang="ts">
  import {
    coverageProfile,
    membershipSource,
    profileFor,
    switchCoverageProfile
  } from '#lib/map/coverageProfile.ts';
  import { profileAvailability } from '#lib/stores/coverage.ts';

  // Passage is a seasonal choice about IUCN ranges; GBIF views have no
  // passage variant, so the control only applies to the IUCN source.
  const iucn = membershipSource(coverageProfile) === 'iucn';
  const passageAvailable = $derived($profileAvailability.available.has('with-passage'));
</script>

<!-- Hidden until the server has built the passage profile; there is no choice to offer otherwise. -->
{#if iucn && (passageAvailable || coverageProfile === 'with-passage')}
  <div class="coverage-control">
    <label
      ><input
        type="checkbox"
        checked={coverageProfile === 'with-passage'}
        onchange={(event) => switchCoverageProfile(profileFor('iucn', event.currentTarget.checked))}
      /> Include passage in map scores</label
    >
  </div>
{/if}

<style>
  .coverage-control {
    margin: 0 0 1rem;
    text-align: left;
  }
  label {
    display: flex;
    align-items: center;
    gap: 0.5rem;
    font-weight: 600;
    font-family: var(--font-sans);
    font-size: var(--font-size-sm);
  }
</style>
