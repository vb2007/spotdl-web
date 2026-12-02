<script lang="ts">
	import { onMount } from 'svelte';
	import { afterNavigate, replaceState } from '$app/navigation';
	import { page } from '$app/state';
	import { resolve } from '$app/paths';
	import { consumeSessionEnded } from '$lib/stores/sessionEnded';
	import * as api from '$lib/api';
	import * as m from '$lib/paraglide/messages';
	import { counted } from '$lib/i18n/format';
	import { apiErrorText } from '$lib/i18n/errors';
	import { rememberSignInNext, safeNext } from '$lib/nextPath';
	import Tuner from './Tuner.svelte';

	// v73: "Sign in with vb2007.hu". The one action leaves for vb2007.hu (through the backend's
	// start, which keeps where to go after); its sign-in page takes every method it has, and
	// /login/callback brings the answer back. A refusal comes back here as `?error=<code>`.
	const next = safeNext(page.url.searchParams.get('next'));
	const startUrl = api.loginStartUrl(next);
	// v67: a share opened signed out (v65) comes back here with `next=/share…`: say it's waiting,
	// or the person coming from the share sheet takes it for lost.
	const forShare = (next ?? '').startsWith('/share');
	// v47: the session ended under this tab, found by a request's 401 (page state) or by the
	// layout on a navigation (the module flag).
	const sessionEnded = consumeSessionEnded();
	// Its line is held from the first paint whenever it applies, so the sentence arriving (or
	// an error clearing it) never moves the action under a finger.
	const showEnded = page.state.sessionEnded === true || sessionEnded !== null;
	// v69: the admin removed this address (the stream or a request's 401 said so, here or in
	// another tab, or on this tab's reload).
	const accessRemoved = page.state.accessRemoved === true || sessionEnded === 'access_removed';
	// v74: vb2007.hu suspended the account (the stream said so). Page state only: a reload, or a tab
	// that had no stream open, says the session ended.
	const accountSuspended = page.state.accountSuspended === true;

	// The codes the start and the callback send back, each with its own sentence (i18n/errors.ts).
	// Anything else in the address says nothing: it isn't this app's answer.
	const SIGN_IN_ERRORS = new Set([
		'login_denied',
		'login_expired',
		'login_failed',
		'login_not_allowed',
		'account_suspended',
		'login_unavailable'
	]);

	let endedText = $state('');
	let errorMessage = $state('');
	// Leaving for vb2007.hu: the needle tunes until the page goes.
	let leaving = $state(false);
	let action: HTMLAnchorElement | undefined = $state();

	/** v53: the login limit says how long it holds (up to 15 minutes) when it knows. */
	function limitText(retryAfter: number): string {
		if (!(retryAfter > 0)) return m.login_error_rate_limited();
		return m.login_error_rate_limited_for(counted(Math.ceil(retryAfter / 60)));
	}

	function returnedError(params: URLSearchParams): string {
		const code = params.get('error');
		if (code === 'rate_limited') return limitText(Number(params.get('retry_after')));
		// The callback's post never got an answer (the network, the api down).
		if (code === 'unreachable') return m.login_error_unreachable();
		if (code && SIGN_IN_ERRORS.has(code)) return apiErrorText(new api.ApiError(0, code, code));
		return '';
	}

	// After the first navigation, not on mount: the router must exist for replaceState.
	afterNavigate(({ to }) => {
		const said = to ? returnedError(to.url.searchParams) : '';
		if (!said) return;
		// Read once: off the address (keeping `next`), so a reload or Back doesn't say it again.
		const here = next ? `${resolve('/login')}?${new URLSearchParams({ next })}` : resolve('/login');
		// eslint-disable-next-line svelte/no-navigation-without-resolve -- /login plus the `next` safeNext checked, which resolve() can't type
		replaceState(here, {});
		// Later than the layout's own focus move on an in-app arrival (it goes to the heading after
		// a tick), and after the alert line (on the page from the start) is there to announce it:
		// focus on the action, the way to try again.
		setTimeout(() => {
			endedText = '';
			errorMessage = said;
			action?.focus();
		});
	});

	onMount(() => {
		if (!showEnded) return;
		// Read once: cleared from this history entry, so Back to it later (after a deliberate
		// sign-out) doesn't say the session ended.
		if (page.state.sessionEnded) replaceState('', {});
		// The status region is on the page from the start and its sentence arrives after it (a
		// region inserted together with its text often goes unannounced), once the layout has
		// moved focus to the heading.
		const timer = setTimeout(() => {
			endedText = accessRemoved
				? m.login_access_removed()
				: accountSuspended
					? m.login_error_suspended()
					: m.login_session_ended();
		}, 250);
		return () => clearTimeout(timer);
	});
</script>

<svelte:head>
	<title>{m.login_title()}</title>
</svelte:head>

<!-- Back from vb2007.hu (the browser's page cache keeps this one as it was left): ready again. -->
<svelte:window onpageshow={() => (leaving = false)} />

<Tuner sweeping={leaving}>
	<div class="heading">
		<h1 class="mono">{m.login_heading()}</h1>
		<!-- v43 (F31): which account this wants. -->
		<p class="hint">{m.login_hint()}</p>
		{#if forShare}
			<p class="hint">{m.login_share_waiting()}</p>
		{/if}
		<!-- v47: arrived here because the session ended mid-page (a 401), not by signing out. -->
		<p class="ended" class:reserved={showEnded} role="status">
			{errorMessage ? '' : endedText}
		</p>
	</div>

	<!-- A link, not a button: it leaves for the start (a full navigation, which the client router
	     must not take), and Enter, a middle click and the installed app all treat it as one. -->
	<!-- eslint-disable svelte/no-navigation-without-resolve -- an API route the server answers with a redirect, not a page of this app -->
	<a
		bind:this={action}
		class="btn connect"
		href={startUrl}
		data-sveltekit-reload
		aria-describedby="login-error"
		onclick={(event) => {
			// A new tab or window (a modifier held) leaves this page where it is.
			if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
			// Replacing this entry, as the redirect here replaced the share's (v65): after the
			// sign-in, Back never comes through /login to a confirm again.
			event.preventDefault();
			leaving = true;
			errorMessage = '';
			rememberSignInNext(next);
			window.location.replace(startUrl);
		}}
	>
		{leaving ? m.login_connecting() : m.login_signin()}
	</a>
	<!-- eslint-enable svelte/no-navigation-without-resolve -->

	<!-- One live region: role="alert" alone (it was also aria-live="polite", F31). -->
	<p id="login-error" class="error" role="alert">
		{errorMessage}
	</p>
</Tuner>

<style>
	/* v47: the app's one button, a size up: the form's single action. v73: a link to the start,
	   drawn as that same button. */
	.connect {
		display: block;
		margin-top: var(--space-2);
		padding: var(--space-3);
		text-align: center;
		text-decoration: none;
	}

	.ended {
		font-size: var(--fs-detail);
		color: var(--text-primary);
	}

	.ended.reserved {
		min-height: 1.5em;
	}

	.ended:empty:not(.reserved) {
		position: absolute;
		width: 1px;
		height: 1px;
		overflow: hidden;
		clip-path: inset(50%);
	}

	.error {
		min-height: 1.25rem;
		color: var(--fail);
		font-size: var(--fs-detail);
	}
</style>
