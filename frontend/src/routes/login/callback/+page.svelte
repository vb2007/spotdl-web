<script lang="ts">
	import { onMount } from 'svelte';
	import { resolve } from '$app/paths';
	import * as api from '$lib/api';
	import * as m from '$lib/paraglide/messages';
	import { clearProgress } from '$lib/stores/progressCache';
	import { safeNext, takeSignInNext } from '$lib/nextPath';
	import Tuner from '../Tuner.svelte';

	// v73: where vb2007.hu sends the browser back, with `code` and `state` (or `error` and
	// `state`). The answer goes to the backend once, which exchanges the code for the identity;
	// then on to where the sign-in was for. A refusal goes back to /login, which says why. Either
	// way this entry is replaced, so the code leaves the history (a reload meanwhile re-posts a
	// spent state: "expired"), and by a full navigation: this document's `no-referrer` policy
	// (nginx) would otherwise follow the app into the next start, whose Referer names its origin
	// (review round 3).
	onMount(async () => {
		const params = new URLSearchParams(window.location.search);
		const state = params.get('state');
		const code = params.get('code') ?? undefined;
		const error = params.get('error') ?? undefined;
		// Where this tab's sign-in was for, by the page's own note: the server's answer says it
		// too, except when it can't tie the callback to the sign-in (review round 3).
		const remembered = takeSignInNext();
		if (!state) {
			toLogin('login_expired', undefined, remembered);
			return;
		}
		try {
			const answer = await api.completeLogin({ state, code, error });
			// v34.2: a fresh identity never inherits another's cached progress ids.
			clearProgress();
			// v65: back to what sent the sign-in (a share opened signed out), if it's a path of
			// this site. This entry is replaced: Back then leaves, never re-running the sign-in.
			window.location.replace(safeNext(answer.next) ?? resolve('/'));
		} catch (err) {
			const params = err instanceof api.ApiError ? err.params : {};
			// v65 (review round 1): a refused sign-in for a share keeps the share waiting on /login.
			toLogin(failure(err), params.retry_after, safeNext(String(params.next ?? '')) ?? remembered);
		}
	});

	/** Back to /login, saying why (its `?error=`) and keeping where it was for, this entry
	 * replaced. */
	function toLogin(error: string, retryAfter?: string | number, next?: string | null) {
		const query: Record<string, string> = { error };
		if (retryAfter !== undefined) query.retry_after = String(retryAfter);
		if (next) query.next = next;
		window.location.replace(`${resolve('/login')}?${new URLSearchParams(query)}`);
	}

	// The sign-in's own answers, each with its sentence on /login.
	const SIGN_IN_CODES = new Set([
		'login_denied',
		'login_expired',
		'login_failed',
		'login_not_allowed',
		'account_suspended',
		'login_unavailable',
		'rate_limited'
	]);

	/** The code /login says a failed callback with. v47: a 502/503/504 that isn't the api's own
	 * answer (no code of the sign-in's: nginx's or Cloudflare's page) is the api not being there,
	 * which is "couldn't reach"; any other unexpected answer is the service's problem (review
	 * round 1: a non-JSON 5xx came back as `server_error`, which /login said nothing for). */
	function failure(err: unknown): string {
		if (!(err instanceof api.ApiError)) return 'unreachable';
		if (err.code && SIGN_IN_CODES.has(err.code)) return err.code;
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
