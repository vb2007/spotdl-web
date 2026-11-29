<script lang="ts">
	import type { Snippet } from 'svelte';
	import * as m from '$lib/paraglide/messages';
	import { formatNumber } from '$lib/i18n/format';

	// v73: /login's "tuning in" instrument (DESIGN.md), shared by /login and /login/callback, the
	// sign-in's second real use: the stage, the ident and the card with its dial. Scoped to this
	// route, not a shared component. The needle sweeps (amber) only while the sign-in is under way.
	let { sweeping = false, children }: { sweeping?: boolean; children: Snippet } = $props();
</script>

<main id="main" class="stage">
	<!-- v46: no language switch here (owner's rule, PR #68): signed out, the page speaks the
	     browser's language; a preference is picked on /account and applies once signed in. -->
	<div class="ident">
		<!-- i18n-ignore: the wordmark is a name, the same in every language. -->
		<span class="label">SPOTDL // WEB</span>
		<span class="label dim">{m.login_ident_receiver()}</span>
	</div>

	<div class="panel">
		<div class="dial" aria-hidden="true">
			<!-- v47: each tick at its own fraction of the dial, the last one at its end. -->
			{#each Array(21) as _, i (i)}
				<span
					class="tick"
					class:major={i % 5 === 0}
					class:first={i === 0}
					class:last={i === 20}
					style:left="calc((100% - 1px) * {i / 20})"
				>
					{#if i % 5 === 0}
						<span class="freq mono"
							>{formatNumber(88 + (i / 5) * 4, { minimumFractionDigits: 1 })}</span
						>
					{/if}
				</span>
			{/each}
			<span class="needle" class:sweeping></span>
		</div>

		{@render children()}
	</div>
</main>

<style>
	/* v47: anchored near the top, not centred, so the error line growing under the button never
	   moves the whole card. */
	.stage {
		min-height: 100dvh;
		display: flex;
		flex-direction: column;
		align-items: center;
		justify-content: flex-start;
		gap: var(--space-6);
		padding: clamp(var(--space-5), 16vh, 10rem) var(--space-5) var(--space-5);
	}

	.ident {
		display: flex;
		flex-direction: column;
		align-items: center;
		gap: var(--space-1);
	}

	.ident .dim {
		color: var(--text-dim);
	}

	.panel {
		width: 100%;
		max-width: 22rem;
		padding: var(--space-6) var(--space-5) var(--space-5);
		display: flex;
		flex-direction: column;
		gap: var(--space-4);
	}

	/* v47: clipped sideways: the needle moves by transform across a box the dial's width, which
	   at mid-sweep would otherwise widen the page on a phone. Clip, not hidden: the frequency
	   labels below the dial still show. */
	.dial {
		position: relative;
		overflow-x: clip;
		height: 2rem;
		border-bottom: 1px solid var(--line);
		margin-bottom: var(--space-4);
	}

	.tick {
		position: absolute;
		bottom: 0;
		height: 0.5rem;
		border-left: 1px solid var(--line-bright);
	}

	.freq {
		position: absolute;
		top: 100%;
		left: 50%;
		transform: translateX(-50%);
		margin-top: var(--space-1);
		font-size: var(--fs-label);
		color: var(--text-dim);
		white-space: nowrap;
	}

	/* The end labels stay inside the dial instead of overhanging the column. */
	.tick.first .freq {
		left: 0;
		transform: none;
	}

	.tick.last .freq {
		left: auto;
		right: 0;
		transform: none;
	}

	.tick.major {
		height: 0.875rem;
		border-left-color: var(--text-dim);
	}

	/* F10 (the v40 verdict): at rest the needle is muted chrome with no glow. It takes the
	   amber and its glow only while sweeping, the one moment the dial is really tuning.
	   v47 (F33): it moves by transform, not `left`. The element spans the dial less the
	   needle's own width, the visible needle is its ::before, and translateX(100%) carries
	   it to the far end with no layout per frame. */
	.needle {
		position: absolute;
		bottom: -1px;
		left: 0;
		width: calc(100% - 2px);
		height: 1.5rem;
		pointer-events: none;
	}

	.needle::before {
		content: '';
		position: absolute;
		inset: 0 auto 0 0;
		width: 2px;
		background: var(--text-muted);
	}

	.needle.sweeping {
		animation: sweep 1.4s var(--ease-signal) infinite;
	}

	.needle.sweeping::before {
		background: var(--signal);
		box-shadow: 0 0 6px 1px var(--signal-glow);
	}

	@media (prefers-reduced-motion: reduce) {
		.needle.sweeping {
			animation: none;
			opacity: 0.6;
		}
	}

	@keyframes sweep {
		0% {
			transform: translateX(0);
		}
		50% {
			transform: translateX(100%);
		}
		100% {
			transform: translateX(0);
		}
	}

	/* The card's heading and its lines, the same on both pages. */
	.panel :global(.heading) {
		display: flex;
		flex-direction: column;
		gap: var(--space-1);
	}

	.panel :global(h1) {
		font-size: var(--fs-lead);
		font-weight: var(--fw-strong);
		letter-spacing: 0.16em;
		color: var(--text-primary);
	}

	.panel :global(.hint) {
		font-size: var(--fs-detail);
		color: var(--text-muted);
	}
</style>
