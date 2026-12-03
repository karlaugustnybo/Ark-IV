import type { components } from '#lib/api/schema.d.ts';

/** One served dataset; the backend's `ProfileId`. */
export type CoverageProfile = components['schemas']['CoverageProfile']['id'];
/** Which evidence places species in cells. Passage applies to IUCN ranges only. */
export type MembershipSource = 'iucn' | 'gbif' | 'combined';

const profiles: readonly CoverageProfile[] = ['resident', 'with-passage', 'gbif', 'combined'];
export const membershipSources: readonly MembershipSource[] = ['iucn', 'gbif', 'combined'];

export function selectedCoverageProfile(search: string): CoverageProfile {
  const value = new URLSearchParams(search).get('coverage_profile');
  return profiles.find((profile) => profile === value) ?? 'resident';
}

export function membershipSource(profile: CoverageProfile): MembershipSource {
  return profile === 'gbif' || profile === 'combined' ? profile : 'iucn';
}

export function profileFor(source: MembershipSource, passage: boolean): CoverageProfile {
  if (source !== 'iucn') return source;
  return passage ? 'with-passage' : 'resident';
}

export function coverageUrl(value: string, profile: CoverageProfile): string {
  const [withoutHash, hash] = value.split('#', 2);
  const index = withoutHash.indexOf('?');
  const path = index < 0 ? withoutHash : withoutHash.slice(0, index);
  const query = new URLSearchParams(index < 0 ? '' : withoutHash.slice(index + 1));
  query.set('coverage_profile', profile);
  return `${path}?${query}${hash === undefined ? '' : '#' + hash}`;
}

export const coverageProfile: CoverageProfile =
  typeof window === 'undefined' ? 'resident' : selectedCoverageProfile(window.location.search);

export function withCoverageProfile(value: string): string {
  return coverageUrl(value, coverageProfile);
}

/** Reload the page on another dataset so every map and request cache starts clean. */
export function switchCoverageProfile(profile: CoverageProfile): void {
  const url = new URL(window.location.href);
  if (profile === 'resident') url.searchParams.delete('coverage_profile');
  else url.searchParams.set('coverage_profile', profile);
  window.location.assign(url);
}
