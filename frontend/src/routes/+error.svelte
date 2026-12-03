<script lang="ts">
  import { page } from '$app/state';
  import { withCoverageProfile } from '#lib/map/coverageProfile.ts';

  const notFound = $derived(page.status === 404);
  const heading = $derived(notFound ? 'Page not found' : 'Something went wrong');
</script>

<svelte:head><title>{heading} · Ark-IV</title></svelte:head>

<main class="main-content error-page">
  <p class="status">{page.status}</p>
  <h1>{heading}</h1>
  <p>
    {notFound
      ? 'This address does not match any Ark-IV page.'
      : (page.error?.message ?? 'The page could not be loaded.')}
  </p>
  <p>
    Go to the <a href={withCoverageProfile('/')}>home page</a>, the
    <a href={withCoverageProfile('/table')}>table</a>, or the
    <a href={withCoverageProfile('/map')}>map</a>.
  </p>
</main>

<style>
  .error-page {
    max-width: 36rem;
    margin-inline: auto;
    padding: var(--space-xl) var(--space-s);
  }
  .status {
    margin: 0;
    color: var(--color-light-brown);
    font-family: var(--font-mono);
    letter-spacing: 0.08em;
  }
  h1 {
    margin-top: 0.25rem;
  }
</style>
