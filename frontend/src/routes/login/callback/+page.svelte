<script lang="ts">
	import { onMount } from 'svelte';
	import { goto } from '$app/navigation';
	import { resolve } from '$app/paths';
	import * as api from '$lib/api';
	import * as m from '$lib/paraglide/messages';
	import { clearProgress } from '$lib/stores/progressCache';
	import { safeNext } from '$lib/nextPath';
	import Tuner from '../Tuner.svelte';

	// v73: where vb2007.hu sends the browser back, with `code` and `state` (or `error` and
	// `state`). The answer goes to the backend once, which exchanges the code for the identity;
	// then on to where the sign-in was for. A refusal goes back to /login, which says why. Either
	// way this entry is replaced, so the code leaves the history (a reload meanwhile re-posts a
	// spent state: "expired").
	onMount(async () => {
		const params = new URLSearchParams(window.location.search);
		const state = params.get('state');
		const code = params.get('code') ?? undefined;
		const error = params.get('error') ?? undefined;
		if (!state) {
			await toLogin('login_expired');
			return;
		}
		try {
			const answer = await api.completeLogin({ state, code, error });
			// v34.2: a fresh identity never inherits another's cached progress ids.
			clearProgress();
			// v65: back to what sent the sign-in (a share opened signed out), if it's a path of
			// this site. This entry is replaced: Back then leaves, never re-running the sign-in.
			const next = safeNext(answer.next);
			// eslint-disable-next-line svelte/no-navigation-without-resolve -- `next` is a same-origin path safeNext checked, query included, which resolve() can't type
			await goto(next ?? resolve('/'), { replaceState: true });
		} catch (err) {
			const wait = err instanceof api.ApiError ? err.params.retry_after : undefined;
			await toLogin(failure(err), wait);
		}
	});

	/** Back to /login, saying why (its `?error=`), this entry replaced. */
	function toLogin(error: string, retryAfter?: string | number) {
		const query = {
			error,
			...(retryAfter === undefined ? {} : { retry_after: String(retryAfter) })
		};
		// eslint-disable-next-line svelte/no-navigation-without-resolve -- /login plus its query, which resolve() can't type
		return goto(`${resolve('/login')}?${new URLSearchParams(query)}`, { replaceState: true });
	}

	/** The code /login says a failed callback with. v47: a 502/503/504 without a code of ours is
	 * the proxy in front saying the api isn't there, which is "couldn't reach". */
	function failure(err: unknown): string {
		if (!(err instanceof api.ApiError)) return 'unreachable';
		if (err.code) return err.code;
		if ([502, 503, 504].includes(err.status)) return 'unreachable';
		return err.status >= 500 ? 'login_unavailable' : 'login_failed';
	}
</script>

<svelte:head>
	<title>{m.login_title()}</title>
</svelte:head>

<Tuner sweeping>
	<div class="heading">
		<h1 class="mono">{m.login_callback_heading()}</h1>
		<p class="hint" role="status">{m.login_callback_status()}</p>
	</div>
</Tuner>
