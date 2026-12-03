import { redirect } from '@sveltejs/kit';
import type { PageLoad } from './$types';

// The retired "About the data" page now lives on as /methodology; old links keep their query.
export const prerender = false;
export const load: PageLoad = ({ url }) => redirect(308, `/methodology${url.search}`);
