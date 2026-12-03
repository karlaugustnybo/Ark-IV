import { readable } from 'svelte/store';
import { api } from '#lib/api/client.ts';
import type { CoverageProfile } from '#lib/map/coverageProfile.ts';

export type ProfileAvailability = {
  /** Profiles the server has built and configured. */
  available: ReadonlySet<CoverageProfile>;
  loading: boolean;
  error: string;
};

/** Built coverage profiles, fetched once per page for every coverage control. */
export const profileAvailability = readable<ProfileAvailability>(
  { available: new Set(), loading: true, error: '' },
  (set) => {
    const controller = new AbortController();
    api
      .coverageProfiles(controller.signal)
      .then((result) =>
        set({
          available: new Set(result.profiles.filter((p) => p.available).map((p) => p.id)),
          loading: false,
          error: ''
        })
      )
      .catch((reason) => {
        if (controller.signal.aborted) return;
        set({
          available: new Set(),
          loading: false,
          error: reason instanceof Error ? reason.message : 'Coverage settings unavailable'
        });
      });
    return () => controller.abort();
  }
);
