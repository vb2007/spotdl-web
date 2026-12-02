import { derived, get, writable } from 'svelte/store';
import { dismissConfirm } from './confirm';
import { clearRowNotices } from './rowNotices';
import { resetLists } from '$lib/keyboard/lists';
import { resetKeyboard } from '$lib/keyboard/registry';
import * as api from '$lib/api';
import { clearProgress, forgetProgress, recallProgress, rememberProgress } from './progressCache';
import type {
	Job,
	JobsPage,
	JobStatusEvent,
	JobTracksPage,
	StreamEvent,
	Track,
	TrackJobSummary,
	TrackState,
	TracksPage,
	TrackWithJob,
	View
} from '$lib/api';

/** States nothing in this app ever transitions a track *out of* -- `waiting`/
 * `lookup_failed` don't qualify since retry-now can revive them back to `waiting`. A
 * track's own real (uninterruptible) download can keep publishing stray `downloading`
 * progress events for several seconds after a cancel has already landed (spotdl's
 * progress callback has no idea a cancel happened -- see CLAUDE.md's v10 gotchas); once
 * a track is known to be in one of these states, any further event for it is necessarily
 * stale and must be ignored, not applied. */
const TRULY_TERMINAL_STATES = new Set<TrackState>(['completed', 'skipped_duplicate', 'cancelled']);

/** v40.2: states that end a Waterfall lane at once, skipping the v23 grace window. That
 * window bridges a fast fail-then-redispatch cycle, and nothing automatic ever
 * re-dispatches a `lookup_failed` track, so for one it only ever left a frozen "live"
 * lane up to a minute after its job already read settled. Not added to
 * TRULY_TERMINAL_STATES: a hand retry does revive it, and that retry's own `downloading`
 * event brings the lane back by itself. */
const LANE_ENDING_STATES = new Set<TrackState>([...TRULY_TERMINAL_STATES, 'lookup_failed']);

/** v54 (U1): `mine` says whether the lane is the viewer's own download, the only kind that
 * may warm the page amber (DESIGN.md §2), and `owner` names whose it is (display name) in the
 * admin's `all`/`others` views. Both `undefined` until known: a lane that arrived by SSE, whose
 * payloads name no owner (v17), waits for `resolveLaneOwners`. */
export type LiveTrack = Track & { progress?: number; mine?: boolean; owner?: string };
export type LiveTrackWithJob = TrackWithJob & { progress?: number };

export type Scope = 'jobs' | 'tracks';

export interface Filters {
	scope: Scope;
	q: string;
	/** Job rollup-status tokens (`statusKey()` form) -- meaningful only in `scope: 'jobs'`. */
	status: string[];
	/** Track-state tokens -- meaningful only in `scope: 'tracks'`. */
	state: string[];
	includeArchived: boolean;
	sort: string;
	dir: 'asc' | 'desc';
}

const DEFAULT_FILTERS: Filters = {
	scope: 'jobs',
	q: '',
	status: [],
	state: [],
	includeArchived: false,
	sort: 'created_at',
	dir: 'desc'
};

export type PageItem = Job | LiveTrackWithJob;

export function isTrackItem(item: PageItem): item is LiveTrackWithJob {
	return 'job' in item;
}

interface PageState {
	items: PageItem[];
	nextCursor: string | null;
	totalEstimate: number;
	countsByStatus: Record<string, number>;
	/** v35 (g): the Tracks scope's per-state chip counts; `{}` in the Jobs scope. */
	countsByState: Record<string, number>;
	loading: boolean;
	loadingMore: boolean;
	/** v46: the failure itself, not its text: the page renders it with `errorText` at display
	 * time, so a language switch elsewhere doesn't leave it in the old language. */
	error: StoredError | null;
	/** v42: a failed "load more" -- kept apart from `error` (the page itself failing), so
	 * the rows already loaded stay on screen and the button retries just that page. */
	moreError: StoredError | null;
}

/** v46: a caught error, boxed so even a thrown falsy value reads as "failed". */
export interface StoredError {
	err: unknown;
}

const EMPTY_PAGE: PageState = {
	items: [],
	nextCursor: null,
	totalEstimate: 0,
	countsByStatus: {},
	countsByState: {},
	loading: false,
	loadingMore: false,
	error: null,
	moreError: null
};

export interface ExpandedJob {
	items: LiveTrack[];
	nextCursor: string | null;
	countsByState: Record<string, number>;
	loading: boolean;
	loadingMore: boolean;
	error: StoredError | null;
	/** v47: the error came from a re-read of the whole list (opening it, or a cancel's), not
	 * from "load more": the list offers its own retry for it, whatever pages remain. */
	rereadFailed?: boolean;
}

function newExpandedJob(): ExpandedJob {
	return {
		items: [],
		nextCursor: null,
		countsByState: {},
		loading: false,
		loadingMore: false,
		error: null
	};
}

/** Groups a flat Tracks-scope page into per-job sections in the order each job's first
 * matching track appears, preserving the server's own ordering within and across groups
 * -- the "Tracks scope auto-expands matching jobs" view (v20 plan). Pure/derivable, not
 * store state, so it's exposed as a plain function rather than another writable. */
export function groupTracksByJob(
	items: LiveTrackWithJob[]
): { job: TrackJobSummary; tracks: LiveTrackWithJob[] }[] {
	const order: string[] = [];
	const groups: Record<string, { job: TrackJobSummary; tracks: LiveTrackWithJob[] }> = {};
	for (const item of items) {
		if (!groups[item.job.id]) {
			groups[item.job.id] = { job: item.job, tracks: [] };
			order.push(item.job.id);
		}
		groups[item.job.id].tracks.push(item);
	}
	return order.map((id) => groups[id]);
}

function createQueueStore() {
	const filters = writable<Filters>({ ...DEFAULT_FILTERS });
	const page = writable<PageState>({ ...EMPTY_PAGE });
	const expanded = writable<Record<string, ExpandedJob>>({});

	/** Waterfall's "what's downloading right now" view -- fed by SSE, and (v34) re-hydrated
	 * from REST on every `reload()` (`hydrateLive` below), which also runs on every stream
	 * (re)connect. Before v34 this was SSE-only, so a hard refresh emptied it until the
	 * track's *next* event: a download's progress ticks are seconds apart (25% -> 40% was
	 * a ~6s silent gap on the real stack), so a reload in that gap showed "0 lanes" while
	 * the worker was mid-download.
	 *
	 * "Active" means exactly `downloading`, the backend's own state, nothing more. A track
	 * sitting in the pacing delay is still `pending`/`queued` in the database
	 * (`download_track` only sets `downloading` *after* `pacing_delay()`'s sleep, and
	 * publishes nothing during it), and the backend can't tell "pacing" apart from
	 * "queued behind something else" -- so it gets no lane here, before or after a reload;
	 * its job row already shows it as active. (v34's recorded decision: no invented
	 * "next up -- pacing" lane.)
	 *
	 * `worker-dl` runs `--concurrency=1` (CLAUDE.md invariant), so this normally holds at
	 * most one entry; an admin's all-users pattern-subscribe sees the same single global
	 * slot, not one per user. (Since v34 hydrates every `downloading` row, a row orphaned by
	 * a crashed worker can briefly add a second lane until beat's stale sweep reclaims it --
	 * the database's truth, shown as-is.) With so few entries there is no meaningful order
	 * to preserve and therefore nothing for an `updatedAt` tiebreaker to do -- unlike the retired QueueTable, nothing here ever re-sorts a live
	 * -patched row (every row below patches in place inside a server-ordered page), so the
	 * v09 "completed track visibly jumps/vanishes" failure mode has no client sort left to
	 * reintroduce it. */
	const liveActive = writable<Record<string, LiveTrack>>({});

	/** A job between "submitted" and "its tracks exist" (or one whose expansion failed
	 * with zero tracks) has nothing else in the UI to represent it -- same v09 rationale as
	 * before, just fed by push (SSE + the optimistic post-submit insert) instead of derived
	 * from a full local mirror, plus (v34) the same REST re-hydration as `liveActive`: jobs
	 * whose rollup status is `expanding` or `failed` (lifecycle `failed` *is* "expansion
	 * errored, zero tracks"). Before v34 a reload dropped both, and a failed job never came
	 * back at all, since nothing publishes again for it until someone dismisses it. */
	const incoming = writable<Record<string, Job>>({});

	/** v54: the admin's mine/all/others scope (v17's `allUsers`, now three-way). */
	let view: View = 'mine';
	/** v54 (U1): the signed-in viewer's email (lower-cased), set by the page, so a lane in `all`
	 * can tell the viewer's own downloads from everyone else's. */
	let viewerEmail: string | null = null;
	let pageFetchSeq = 0;

	/** v34 merge rule: SSE wins over an older REST snapshot. Every live signal for an id
	 * (an SSE event, this session's own submit/cancel) stamps it with the next value of
	 * `liveEventCounter`; `hydrateLive` notes the counter when its requests start, and on
	 * resolve leaves alone every id stamped after that point -- whatever the snapshot says
	 * about it is at best as new as the event, and possibly older (a `downloading` row read
	 * just before a `completed` event that beat the response back). `liveHydrateSeq` is the
	 * usual `pageFetchSeq`-style guard: a hydration superseded by a newer one, a scope
	 * switch or a reset is dropped on arrival. */
	let liveHydrateSeq = 0;
	/** Bumped by `reset()` and `setView()`: an async SSE handler that awaited across
	 * one of them is acting for a previous identity/scope and must drop its result. */
	let storeEpoch = 0;
	let liveEventCounter = 0;
	const liveTrackTouchedAt: Record<string, number> = {};
	const incomingTouchedAt: Record<string, number> = {};

	function touchLiveTrack(trackId: string): void {
		liveTrackTouchedAt[trackId] = ++liveEventCounter;
	}

	function touchIncoming(jobId: string): void {
		incomingTouchedAt[jobId] = ++liveEventCounter;
	}

	function clearLiveTouches(): void {
		for (const id of Object.keys(liveTrackTouchedAt)) delete liveTrackTouchedAt[id];
		for (const id of Object.keys(incomingTouchedAt)) delete incomingTouchedAt[id];
	}
	const expandedFetchSeq: Record<string, number> = {};

	// Coarse-vs-fine event filtering: a `downloading` track can publish many same-state
	// progress-percent ticks per second. Refreshing a job row's aggregate counts/rollup on
	// every tick would hammer the API for no visible benefit (the row already shows
	// "active" throughout); only an actual state *change* warrants re-fetching the row.
	const lastKnownTrackState: Record<string, TrackState> = {};
	const pendingJobRefresh = new Set<string>();
	let jobRefreshTimer: ReturnType<typeof setTimeout> | undefined;

	function scheduleJobRefresh(jobId: string): void {
		pendingJobRefresh.add(jobId);
		clearTimeout(jobRefreshTimer);
		jobRefreshTimer = setTimeout(flushJobRefreshes, 400);
		scheduleTrackCountsRefresh();
	}

	/** v62 (F3): refreshes that failed for any reason but a 404 (the network, a 5xx): the row
	 * stays as it was and is asked for again on the next event, whichever job it's for. A
	 * reconnect's reload re-reads every row anyway, so it clears them. Job events whose fetch
	 * failed are kept whole, so their retry also updates the incoming overlay. */
	const failedRowRefreshes = new Set<string>();
	const failedJobEvents = new Map<string, Extract<StreamEvent, { type: 'job.state' }>>();

	// At most one retry a second: a download's progress ticks are events too, and a job the api
	// keeps failing on must not cost a request per tick (review round 1).
	let retryTimer: ReturnType<typeof setTimeout> | undefined;
	function scheduleRetries(): void {
		if (retryTimer !== undefined || (failedRowRefreshes.size === 0 && failedJobEvents.size === 0))
			return;
		retryTimer = setTimeout(() => {
			retryTimer = undefined;
			retryFailedRefreshes();
		}, 1000);
	}

	function retryFailedRefreshes(): void {
		for (const jobId of failedRowRefreshes) scheduleJobRefresh(jobId);
		failedRowRefreshes.clear();
		const events = [...failedJobEvents.values()];
		failedJobEvents.clear();
		for (const event of events) applyJobEvent(event);
	}

	/** Only a 404 says a job is gone (deleted, or no longer this session's to see). */
	function isGone(err: unknown): boolean {
		return err instanceof api.ApiError && err.status === 404;
	}

	// v62 (F1/F2): the jobs scope's state chips (`countsByStatus`) cover jobs off the loaded
	// page, so a status move must reach them without the row. The server publishes each move
	// (`job.status`, old -> new); this store applies it here.
	/** The status each job is counted under in `countsByStatus`, where this store knows it:
	 * from the page response that counted it, or the last move applied to it. A move goes from
	 * here, so a move already counted (by a snapshot taken after it, or by the row's refresh)
	 * is never counted again. */
	const countedJobStatus: Record<string, string> = {};
	/** Jobs a `job.status` event has spoken for: from then on only events move their count. A
	 * row refresh (`getJob`) can answer with a status older than an event already applied. A
	 * job no event has reached (a server from before v62, a lost publish) still moves from its
	 * row, as v40.2 did. */
	const statusEventJobs = new Set<string>();
	/** F2: bumped by every count move an event applies, and stamped on its job. A page response
	 * whose request started before a job's latest move holds that job's older status. */
	let countMoveSeq = 0;
	const jobCountMovedAt: Record<string, number> = {};

	function shiftCount(
		counts: Record<string, number>,
		from: string | null,
		to: string | null
	): Record<string, number> {
		const next = { ...counts };
		if (from !== null) next[from] = Math.max(0, (next[from] ?? 0) - 1);
		if (to !== null) next[to] = (next[to] ?? 0) + 1;
		return next;
	}

	function forgetJobCounts(): void {
		// The row refreshes still queued belong to the previous identity or scope too; v62's F3
		// retries feed this queue (a leftover fired in the next session: CI, review round 8).
		clearTimeout(jobRefreshTimer);
		pendingJobRefresh.clear();
		clearTimeout(jobCountsTimer);
		jobCountsTimer = undefined;
		clearTimeout(retryTimer);
		retryTimer = undefined;
		lastJobCountsRead = -Infinity;
		jobCountsSeq++;
		for (const id of Object.keys(countedJobStatus)) delete countedJobStatus[id];
		for (const id of Object.keys(jobCountMovedAt)) delete jobCountMovedAt[id];
		statusEventJobs.clear();
	}

	/** A row's own status change (its refresh, this session's cancel): moves its count only
	 * while no event speaks for the job. Returns the counts to keep. */
	function moveCountFromRow(
		counts: Record<string, number>,
		jobId: string,
		rowStatus: string,
		to: string
	): Record<string, number> {
		if (statusEventJobs.has(jobId)) return counts;
		const from = countedJobStatus[jobId] ?? rowStatus;
		countedJobStatus[jobId] = to;
		return from === to ? counts : shiftCount(counts, from, to);
	}

	/** The count a job leaving the counted set (a 404, an archive) takes with it. */
	function uncountJob(jobId: string, rowStatus: string): string {
		const key = countedJobStatus[jobId] ?? rowStatus;
		delete countedJobStatus[jobId];
		return key;
	}

	function applyJobStatusEvent(event: JobStatusEvent): void {
		const id = event.job_id;
		const f = get(filters);
		statusEventJobs.add(id);
		jobCountMovedAt[id] = ++countMoveSeq;
		// The Tracks scope has no job chips; its page reload counts afresh.
		if (f.scope !== 'jobs') {
			delete countedJobStatus[id];
			return;
		}
		// An archived job isn't in the counts unless archived jobs are shown.
		if (event.archived && !f.includeArchived) {
			// Counted until now (its creation event, say, before an enqueue failure archived
			// it): it leaves the counts (review round 1).
			if (id in countedJobStatus) {
				const was = countedJobStatus[id];
				delete countedJobStatus[id];
				page.update((p) => ({ ...p, countsByStatus: shiftCount(p.countsByStatus, was, null) }));
			}
			return;
		}
		// A search also matches a job's tracks, which this store doesn't hold: whether a job off
		// the page is in the searched set at all is unknown, so the counts are asked for.
		if (f.q.trim() && !get(page).items.some((i) => i.id === id)) {
			delete countedJobStatus[id];
			scheduleJobCountsRefresh();
			return;
		}
		const from = id in countedJobStatus ? countedJobStatus[id] : event.prev_status;
		countedJobStatus[id] = event.status;
		// The server doesn't know what it left (a job from before v62, an expired record).
		if (from === undefined) {
			scheduleJobCountsRefresh();
			return;
		}
		if (from === event.status) return;
		page.update((p) => ({
			...p,
			countsByStatus: shiftCount(p.countsByStatus, from, event.status)
		}));
	}

	/** F2: the counts a jobs page response brings, against the moves applied since its request
	 * started (`startedAt`, a `countMoveSeq` value). With none, they're the newest there are.
	 * Otherwise `local` (a "load more": the same set's counts, kept current by those moves)
	 * stays; a full page's counts are corrected for the moved jobs it lists (each from its
	 * listed status to the one counted now), and one moved job it doesn't list means they're
	 * asked for again. Seeds `countedJobStatus` from the rows that weren't moved meanwhile. */
	function settleJobCounts(
		result: JobsPage,
		startedAt: number,
		local: Record<string, number> | null
	): Record<string, number> {
		const movedSince = (id: string) => (jobCountMovedAt[id] ?? 0) > startedAt;
		const moved = Object.keys(jobCountMovedAt).filter(movedSince);
		// The local counts stay, and so does what they count each job under: a row this page
		// lists may already be counted under its new status here while its event is still on
		// the way (review round 1).
		// A "load more" never takes its page's counts (review round 5): they cover the same set
		// as the local ones, which every move keeps current, and a snapshot read just after a
		// commit whose event is still on the way would count that move twice. Drift is the next
		// full reload's to correct.
		if (local !== null) {
			// A moved job this page lists comes with its older row: read it again (review round 3).
			for (const item of result.items) if (movedSince(item.id)) scheduleJobRefresh(item.id);
			return local;
		}
		// The snapshot's counts are adopted: whatever this store knew about a job before the
		// request started is superseded by them (an event lost while the stream was down left it
		// stale, review round 1). A job the snapshot doesn't list then moves from its event's
		// prev_status; one it lists, from its listed status.
		for (const id of Object.keys(countedJobStatus)) {
			if (!movedSince(id)) delete countedJobStatus[id];
		}
		for (const item of result.items) {
			if (!movedSince(item.id)) countedJobStatus[item.id] = api.statusKey(item.status);
		}
		if (moved.length === 0) return result.counts_by_status;
		let counts = result.counts_by_status;
		let unlisted = false;
		for (const id of moved) {
			const listed = result.items.find((i) => i.id === id);
			const now = countedJobStatus[id];
			if (listed === undefined || now === undefined) {
				unlisted = true;
				continue;
			}
			const was = api.statusKey(listed.status);
			if (was !== now) counts = shiftCount(counts, was, now);
			// Its row is as old as its status: read it again.
			scheduleJobRefresh(id);
		}
		if (unlisted) scheduleJobCountsRefresh();
		return counts;
	}

	// F1/F2: one bulk re-read of the jobs scope's counts (a 1-row page carries the same
	// counts_by_status), for a move this store can't place: debounced like the Tracks scope's.
	let jobCountsTimer: ReturnType<typeof setTimeout> | undefined;
	let jobCountsSeq = 0;
	// Review round 1: an aggregate over the whole set, so at most one every few seconds while
	// jobs keep moving (a busy queue under a search), never one a second.
	const JOB_COUNTS_MIN_GAP_MS = 3000;
	let lastJobCountsRead = -Infinity;

	function scheduleJobCountsRefresh(): void {
		if (get(filters).scope !== 'jobs') return;
		// A throttle, not a debounce: one already due stays due, so a steady run of moves can't
		// keep pushing it back (review round 2).
		if (jobCountsTimer !== undefined) return;
		const wait = Math.max(1000, lastJobCountsRead + JOB_COUNTS_MIN_GAP_MS - Date.now());
		jobCountsTimer = setTimeout(() => {
			jobCountsTimer = undefined;
			refreshJobCounts();
		}, wait);
	}

	async function refreshJobCounts(): Promise<void> {
		const f = get(filters);
		if (f.scope !== 'jobs') return;
		const seq = pageFetchSeq;
		const epoch = storeEpoch;
		const countsSeq = ++jobCountsSeq;
		const startedAt = countMoveSeq;
		lastJobCountsRead = Date.now();
		try {
			const result = await api.listJobsPage({
				...currentQueryParams(),
				status: f.status.length ? f.status : undefined,
				limit: 1
			});
			if (seq !== pageFetchSeq || epoch !== storeEpoch || countsSeq !== jobCountsSeq) return;
			const counts = settleJobCounts(result, startedAt, null);
			page.update((p) => ({ ...p, countsByStatus: counts }));
		} catch {
			// Best effort: the chips keep their last counts until the next reload.
		}
	}

	// v35 (g): the Tracks scope's chip counts cover tracks that aren't on the loaded page
	// (or are filtered out of it by the very state chip being counted), so a state change
	// can't be patched into them locally. Re-read them instead: one bulk request (a
	// 1-row page carries the same counts_by_state), debounced like the job-row refresh
	// above and triggered from the same state-change-only paths, never per progress tick.
	let trackCountsTimer: ReturnType<typeof setTimeout> | undefined;
	let trackCountsSeq = 0;

	function scheduleTrackCountsRefresh(): void {
		if (get(filters).scope !== 'tracks') return;
		clearTimeout(trackCountsTimer);
		trackCountsTimer = setTimeout(refreshTrackCounts, 1000);
	}

	async function refreshTrackCounts(): Promise<void> {
		const f = get(filters);
		if (f.scope !== 'tracks') return;
		const seq = pageFetchSeq;
		const epoch = storeEpoch;
		const countsSeq = ++trackCountsSeq;
		try {
			const result = await api.listTracksPage({
				...currentQueryParams(),
				status: f.status.length ? f.status : undefined,
				state: f.state.length ? f.state : undefined,
				limit: 1
			});
			// A full reload, scope/filter change or reset since then has (or will have)
			// its own counts; never let this older read overwrite them.
			// Nor an older counts read that resolves after a newer one.
			if (seq !== pageFetchSeq || epoch !== storeEpoch || countsSeq !== trackCountsSeq) return;
			page.update((p) => ({ ...p, countsByState: result.counts_by_state }));
		} catch {
			// Best effort: the chips keep their last counts until the next reload.
		}
	}

	/** v23: root-caused the Waterfall's appear/disappear/reappear glitch by raw-`curl -N`
	 * capturing a real failing-then-retrying track -- `downloading` to `waiting` landed
	 * under a second apart, then the identical cycle repeated every ~30s (beat's own
	 * dispatch-tick interval -- app/tasks/celery_app.py's `dispatch-due-tracks` schedule)
	 * for as long as the track kept failing fast (docs/GOTCHAS.md's v23 entry has the
	 * full capture, including confirming a short first cut of this fix at 4s wasn't
	 * enough to bridge that real gap). `liveActive`'s add-on-`downloading`/remove-on-
	 * anything-else rule is otherwise correct -- the fix is to debounce the *removal* the
	 * same way scheduleJobRefresh above debounces job-row refreshes: a track leaving
	 * `downloading` stays in `liveActive` (updated in place) for this grace window, and
	 * only actually drops out if no further `downloading` event arrives before the timer
	 * fires. 60s covers the worst case of beat's own 30s tick landing just after a track
	 * becomes due (up to another 30s of pure dispatch latency) -- the realistic minimum
	 * gap between two attempts, e.g. a user clicking "retry now" right after a fast
	 * failure -- while staying a tiny fraction of the real retry ladder's 15-minute
	 * floor, so a genuine multi-minute-or-longer wait still correctly reads as "not
	 * active" almost immediately rather than being misrepresented for its whole
	 * duration. */
	const LIVE_REMOVAL_GRACE_MS = 60000;
	const liveRemovalTimers: Record<string, ReturnType<typeof setTimeout>> = {};

	function clearLiveRemovalTimer(trackId: string): void {
		clearTimeout(liveRemovalTimers[trackId]);
		delete liveRemovalTimers[trackId];
	}

	function scheduleLiveRemoval(trackId: string): void {
		clearLiveRemovalTimer(trackId);
		liveRemovalTimers[trackId] = setTimeout(() => {
			delete liveRemovalTimers[trackId];
			liveActive.update((current) => {
				if (!(trackId in current)) return current;
				const { [trackId]: _drop, ...rest } = current;
				return rest;
			});
		}, LIVE_REMOVAL_GRACE_MS);
	}

	/** Every direct `liveActive.set({})` (a scope switch, a reset) must also cancel any
	 * pending grace-window timers above -- otherwise one fires later against whatever
	 * identity/scope is current by then. Harmless in practice (the timer's own
	 * `trackId in current` guard no-ops against an unrelated store), but a leaked timer
	 * outliving the state it was scheduled for is exactly the kind of thing the v22
	 * store-reset gotcha exists to catch on sight, not just when it happens to matter. */
	function clearAllLiveRemovalTimers(): void {
		for (const trackId of Object.keys(liveRemovalTimers)) clearLiveRemovalTimer(trackId);
	}

	async function flushJobRefreshes(): Promise<void> {
		const ids = [...pendingJobRefresh];
		pendingJobRefresh.clear();
		await Promise.all(ids.map(refreshJobRow));
	}

	/** Single-row refresh, the same pattern every mutating action below already uses
	 * (cancelJob/bumpJob/etc. all patch in exactly one row from their own response) --
	 * not the "per-job request loop" the project's invariant warns against, since this is
	 * one row reacting to one real event, never a loop issued while rendering a listing. */
	async function refreshJobRow(jobId: string): Promise<void> {
		const epoch = storeEpoch;
		let job: Job;
		try {
			job = await api.getJob(jobId);
		} catch (err) {
			if (epoch !== storeEpoch) return;
			// 404 (deleted, or this session lost visibility) -- drop it from view. v62 (F3):
			// only a 404; anything else (the api restarting, the network) says nothing about
			// the job, so the row stays and is asked for again.
			if (isGone(err)) dropPageJob(jobId);
			else failedRowRefreshes.add(jobId);
			return;
		}
		if (epoch !== storeEpoch) return;
		// v40.2: through patchPageJob (no insert, as before) so a status change also moves
		// the state chips' counts -- this used to swap the row only, and a job settling
		// left its chip counted as "active" until the next full reload.
		patchPageJob(job);
	}

	/** Removes a job row that's gone for good (a 404), taking it out of the state chips'
	 * counts with it -- v40.2, the same drift `applyOwnArchiveAction` already guards
	 * against for an archived-away row. */
	function dropPageJob(jobId: string): void {
		const scope = get(filters).scope;
		page.update((p) => {
			const gone = p.items.find((i) => i.id === jobId);
			if (gone === undefined) return p;
			const items = p.items.filter((i) => i.id !== jobId);
			if (scope !== 'jobs') return { ...p, items };
			const key = uncountJob(jobId, api.statusKey((gone as Job).status));
			return {
				...p,
				items,
				totalEstimate: Math.max(0, p.totalEstimate - 1),
				countsByStatus: {
					...p.countsByStatus,
					[key]: Math.max(0, (p.countsByStatus[key] ?? 0) - 1)
				}
			};
		});
	}

	function currentQueryParams() {
		const f = get(filters);
		return {
			// v42: trimmed here, not in the box (which must keep a trailing space while
			// typing): a search of only spaces is no search.
			q: f.q.trim() || undefined,
			includeArchived: f.includeArchived,
			sort: f.sort,
			dir: f.dir,
			view
		};
	}

	/** A full resync: reloads the page *and* re-hydrates the two live overlays. The page
	 * calls it from the stream's `onopen` -- every connect and reconnect, the v08 contract
	 * -- and that is the only resync a mount or scope switch needs (v34.2): a snapshot
	 * taken after the stream has subscribed can't miss an event, while an extra eager one
	 * on mount was always superseded by it (two requests per store per page load). A
	 * filter change only refreshes the page (`reloadPage`); neither overlay is filtered. */
	async function reload(): Promise<void> {
		await Promise.all([reloadPage(), hydrateLive()]);
	}

	/** Shows the loading state until the stream's first `onopen` resync lands -- for a
	 * fresh mount, which no longer fetches eagerly (see `reload`). */
	function beginResync(): void {
		page.update((p) => ({ ...p, loading: true, error: null, moreError: null }));
		// v54: what the others view knew about the viewer's own download is from before this
		// mount (the download may have ended meanwhile); the resync asks again.
		ownElsewhereApplied = ++ownElsewhereSeq;
		ownReceivingElsewhere.set(0);
	}

	/** v34: one bulk request per overlay, issued in parallel -- never a per-row loop. Both
	 * ignore the page's own filters (neither overlay is a filtered view) but honor the
	 * admin all-users scope, so they always agree with the SSE channel this session is
	 * subscribed to. `include_archived` on the tracks side only so a `downloading` row is
	 * never hidden by its parent job's archive flag -- the Waterfall shows what the worker
	 * is doing, not a filtered listing. A failed request leaves both overlays as they are;
	 * the page's own error line already reports an unreachable server. */
	// The backend's own page cap (`pagination.CAP`): failed jobs stay `failed` until
	// dismissed or archived, so the default 50 could hide older ones from a reload. Still
	// one request; past the cap the snapshot is truncated and `merge*` stop pruning.
	const HYDRATE_LIMIT = 1000;

	async function hydrateLive(): Promise<void> {
		const seq = ++liveHydrateSeq;
		const startedAt = liveEventCounter;
		// Its place in line among the own-download answers (see `applyOwnElsewhere`).
		const ownSeq = view === 'others' ? ++ownElsewhereSeq : null;
		const [incomingResult, activeResult, ownResult] = await Promise.allSettled([
			api.listJobsPage({ status: ['expanding', 'failed'], view, limit: HYDRATE_LIMIT }),
			api.listTracksPage({
				state: ['downloading'],
				includeArchived: true,
				view,
				limit: HYDRATE_LIMIT
			}),
			// v54 (U1): in `others`, whether the viewer has a download of their own the view
			// leaves out (one more bulk request).
			view === 'others' ? ownDownloading() : Promise.resolve(null)
		]);
		if (seq !== liveHydrateSeq) return;
		// v62 (F3): a job event whose fetch failed before a full resync (a reconnect) needs no
		// retry: this one re-reads the overlay, and its page reload every row.
		if (incomingResult.status === 'fulfilled') failedJobEvents.clear();
		if (ownSeq !== null && ownResult.status === 'fulfilled') {
			applyOwnElsewhere(ownSeq, ownResult.value ?? 0);
		}
		if (incomingResult.status === 'fulfilled') {
			mergeIncoming(incomingResult.value, startedAt);
		}
		if (activeResult.status === 'fulfilled') {
			mergeActive(activeResult.value, startedAt);
		}
		// A stamp at or before this hydration's start can't matter to any later one (each
		// starts from a counter value at least this high), so drop them. This bounds the
		// maps to the ids touched since the last applied hydration, not since the tab
		// opened; on a long-lived stream with no reloads they still grow, the same way
		// `lastKnownTrackState` does.
		for (const touchedAt of [liveTrackTouchedAt, incomingTouchedAt]) {
			for (const [id, stamp] of Object.entries(touchedAt)) {
				if (stamp <= startedAt) delete touchedAt[id];
			}
		}
	}

	/** Whether nothing live has said anything about `id` since a hydration started --
	 * i.e. whether that hydration's snapshot is the newest thing known about it. */
	function snapshotIsNewest(touchedAt: Record<string, number>, id: string, startedAt: number) {
		return (touchedAt[id] ?? 0) <= startedAt;
	}

	/** Replaces every entry the snapshot is newest for and leaves the rest alone. An entry
	 * missing from a *complete* snapshot (no `next_cursor`) has left `expanding`/`failed`
	 * while this session wasn't listening, so it goes; a truncated snapshot can't prove
	 * that, so absent entries stay. */
	function mergeIncoming(snapshot: JobsPage, startedAt: number): void {
		const complete = snapshot.next_cursor === null;
		incoming.update((current) => {
			const next: Record<string, Job> = {};
			for (const [id, job] of Object.entries(current)) {
				if (!complete || !snapshotIsNewest(incomingTouchedAt, id, startedAt)) next[id] = job;
			}
			for (const job of snapshot.items) {
				if (snapshotIsNewest(incomingTouchedAt, job.id, startedAt)) next[job.id] = job;
			}
			return next;
		});
	}

	/** Same rule for the Waterfall, with one refinement for rows missing from the
	 * snapshot: a row already in its v23 removal grace window (its last event already left
	 * `downloading`) is left to that timer, which is the flicker bridge working as
	 * designed; a row still marked `downloading` missed the event that ended it (the
	 * stream was down), so it drops now rather than lingering as a stale lane. Progress
	 * isn't persisted server-side, so a hydrated row keeps whatever this tab last saw (or
	 * none, after a hard reload) until the next progress tick fills it in. */
	function mergeActive(snapshot: TracksPage, startedAt: number): void {
		const complete = snapshot.next_cursor === null;
		const listed = new Set(snapshot.items.map((t) => t.id));
		liveActive.update((current) => {
			const next = { ...current };
			for (const [id, existing] of Object.entries(current)) {
				if (listed.has(id) || !complete) continue;
				if (!snapshotIsNewest(liveTrackTouchedAt, id, startedAt)) continue;
				if (existing.state !== 'downloading') continue;
				clearLiveRemovalTimer(id);
				delete next[id];
			}
			for (const { job, ...track } of snapshot.items) {
				if (!snapshotIsNewest(liveTrackTouchedAt, track.id, startedAt)) {
					// A live event is newer than this snapshot's state, but whose lane it is
					// doesn't change: fill that in for a lane the stream couldn't place (v54).
					const lane = next[track.id];
					if (lane && (lane.mine === undefined || lane.owner === undefined)) {
						next[track.id] = {
							...lane,
							mine: lane.mine ?? ownedByViewer(job),
							owner: lane.owner ?? laneOwner(job)
						};
					}
					continue;
				}
				clearLiveRemovalTimer(track.id);
				// Only a lane still mid-attempt keeps its last tick; one in its grace window
				// is showing the *previous* attempt's progress, which this one doesn't share.
				// After a hard reload there's no lane at all: fall back to this browser's
				// last sighting of this same attempt (v34.2, progressCache). v62 (F10): the
				// same *run*, by its start: a re-run that doesn't bump attempt_count (a reclaim,
				// a redelivery) is a new one, and so is a lane whose run ended unseen.
				const existing = current[track.id];
				const run = track.download_started_at ?? null;
				const progress =
					existing?.state === 'downloading' && (existing.download_started_at ?? null) === run
						? existing.progress
						: recallProgress(track.id, run);
				const mine = ownedByViewer(job) ?? existing?.mine;
				next[track.id] = { ...track, progress, mine, owner: laneOwner(job) };
			}
			return next;
		});
	}

	/** The name an `all`/`others` lane shows; none in `mine`, where every lane is the viewer's. */
	function laneOwner(job: TrackJobSummary): string | undefined {
		return view === 'mine' ? undefined : api.displayName(job.owner_username, job.owner_email);
	}

	/** v54 (U1): whether a lane in the current view is the viewer's own, when the view alone
	 * says (`undefined` in `all`, where only its owner can tell). */
	function viewSaysMine(): boolean | undefined {
		if (view === 'mine') return true;
		if (view === 'others') return false;
		return undefined;
	}

	function isViewersJob(job: { owner_email: string }): boolean {
		return viewerEmail !== null && job.owner_email.toLowerCase() === viewerEmail;
	}

	/** Whose a listed lane is, against the viewer the page set (`setViewer`): one listing says
	 * both the owner and, from it, whether it's the viewer's, so the two can't disagree. */
	function ownedByViewer(job: TrackJobSummary): boolean | undefined {
		const byView = viewSaysMine();
		if (byView !== undefined || viewerEmail === null) return byView;
		return isViewersJob(job);
	}

	/** Whether the viewer has a `downloading` track of their own (1 or 0): what tells `others`
	 * whether the viewer's own download (which that view's stream leaves out) is receiving.
	 * One request for one row; only "any" matters. */
	async function ownDownloading(): Promise<number> {
		const own = await api.listTracksPage({
			state: ['downloading'],
			includeArchived: true,
			view: 'mine',
			limit: 1
		});
		return own.items.length;
	}

	/** v54 (U1): the viewer's own `downloading` tracks the `others` view leaves out (its
	 * stream drops the viewer's channel), so their own download still warms the page there.
	 * Always 0 in `mine` and `all`, whose lanes already show them. */
	const ownReceivingElsewhere = writable(0);
	/** Every own-download check (a resync's, a poll's) takes the next number when it starts;
	 * the newest one that actually lands wins, and a failed one discards nothing. */
	let ownElsewhereSeq = 0;
	let ownElsewhereApplied = 0;

	function applyOwnElsewhere(seq: number, n: number): void {
		if (seq <= ownElsewhereApplied) return;
		ownElsewhereApplied = seq;
		ownReceivingElsewhere.set(n);
	}

	/** Re-reads `ownReceivingElsewhere`, in `others` only (the page calls it on its 5s worker
	 * poll; the view's own events can't say when the viewer's download starts or ends). With
	 * the worker idle (`workerBusy` false) nobody is downloading, so it asks nothing. One
	 * request otherwise; a failed one keeps the last value. The page passes the poll's own
	 * answer, still pending: this call's place in line is when the poll was sent. */
	async function refreshOwnElsewhere(workerBusy: boolean | Promise<boolean> = true): Promise<void> {
		if (view !== 'others') return;
		const seq = ++ownElsewhereSeq;
		const epoch = storeEpoch;
		let busy: boolean;
		try {
			busy = await workerBusy;
		} catch {
			return;
		}
		if (epoch !== storeEpoch) return;
		if (!busy) {
			applyOwnElsewhere(seq, 0);
			return;
		}
		try {
			const n = await ownDownloading();
			if (epoch === storeEpoch) applyOwnElsewhere(seq, n);
		} catch {
			// Kept: the stream and the next poll say more.
		}
	}

	let laneOwnersTimer: ReturnType<typeof setTimeout> | undefined;
	let laneOwnersSeq = 0;
	/** Lanes a lookup already placed (or is placing): a lane it couldn't list (it left
	 * `downloading` meanwhile) must not ask again on every progress tick. */
	const lanesLookedUp = new Set<string>();

	/** Throttled, not debounced: progress ticks closer than the wait must not keep pushing the
	 * lookup back. */
	function scheduleLaneOwners(): void {
		if (laneOwnersTimer !== undefined) return;
		laneOwnersTimer = setTimeout(() => {
			laneOwnersTimer = undefined;
			resolveLaneOwners();
		}, 250);
	}

	function forgetLaneLookups(): void {
		clearTimeout(laneOwnersTimer);
		laneOwnersTimer = undefined;
		laneOwnersSeq++;
		lanesLookedUp.clear();
		// Everything in flight belongs to the previous view or identity.
		ownElsewhereApplied = ++ownElsewhereSeq;
		ownReceivingElsewhere.set(0);
	}

	/** v54 (U1): places the `all`/`others` lanes the SSE payloads couldn't: the view's own
	 * `downloading` listing embeds each one's owner, which says whose it is and (in `all`)
	 * whether it's the viewer's. One bulk request, never one per lane. */
	async function resolveLaneOwners(): Promise<void> {
		if (view === 'mine') return;
		const seq = ++laneOwnersSeq;
		const epoch = storeEpoch;
		const lanes = get(liveActive);
		// Lanes that have ended since are forgotten, so a long-lived tab doesn't collect them.
		for (const id of lanesLookedUp) if (!(id in lanes)) lanesLookedUp.delete(id);
		const asked = Object.keys(lanes);
		for (const id of asked) lanesLookedUp.add(id);
		let listed: TracksPage;
		try {
			listed = await api.listTracksPage({
				state: ['downloading'],
				includeArchived: true,
				view,
				limit: HYDRATE_LIMIT
			});
		} catch {
			// Unknown lanes stay neutral and unnamed until the next event or hydration asks again.
			for (const id of asked) lanesLookedUp.delete(id);
			return;
		}
		if (seq !== laneOwnersSeq || epoch !== storeEpoch) return;
		const jobs = new Map(listed.items.map((t) => [t.id, t.job]));
		liveActive.update((current) => {
			let changed = false;
			const next = { ...current };
			for (const [id, lane] of Object.entries(current)) {
				// A lane the lookup didn't list already left `downloading` (or its attempt died
				// first): an unplaced one stays unplaced, which reads as neutral, and its next
				// return to `downloading` asks again.
				const job = jobs.get(id);
				const mine = (job ? ownedByViewer(job) : undefined) ?? lane.mine;
				const owner = job ? laneOwner(job) : lane.owner;
				if (lane.mine !== mine || lane.owner !== owner) {
					next[id] = { ...lane, mine, owner };
					changed = true;
				}
			}
			return changed ? next : current;
		});
	}

	async function reloadPage(): Promise<void> {
		const f = get(filters);
		const seq = ++pageFetchSeq;
		page.update((p) => ({ ...p, loading: true, error: null, moreError: null }));
		try {
			if (f.scope === 'jobs') {
				const startedAt = countMoveSeq;
				const result: JobsPage = await api.listJobsPage({
					...currentQueryParams(),
					status: f.status.length ? f.status : undefined
				});
				if (seq !== pageFetchSeq) return;
				// v62 (F3): every row is read afresh; no row refresh is left to retry.
				failedRowRefreshes.clear();
				const countsByStatus = settleJobCounts(result, startedAt, null);
				// Nothing older than this response can still land (pageFetchSeq), so moves
				// before its start are spent.
				for (const [id, at] of Object.entries(jobCountMovedAt)) {
					if (at <= startedAt) delete jobCountMovedAt[id];
				}
				page.set({
					items: result.items,
					nextCursor: result.next_cursor,
					totalEstimate: result.total_estimate,
					countsByStatus,
					countsByState: {},
					loading: false,
					loadingMore: false,
					error: null,
					moreError: null
				});
			} else {
				const countsSeqAtStart = trackCountsSeq;
				const result = await api.listTracksPage({
					...currentQueryParams(),
					status: f.status.length ? f.status : undefined,
					state: f.state.length ? f.state : undefined
				});
				if (seq !== pageFetchSeq) return;
				page.set({
					items: result.items,
					nextCursor: result.next_cursor,
					totalEstimate: 0,
					countsByStatus: {},
					countsByState: result.counts_by_state,
					loading: false,
					loadingMore: false,
					error: null,
					moreError: null
				});
				// A counts refresh that started during this reload may have read a newer
				// snapshot than these counts (or failed): one more re-read converges on
				// this filter's current numbers either way.
				if (countsSeqAtStart !== trackCountsSeq) scheduleTrackCountsRefresh();
			}
		} catch (err) {
			if (seq !== pageFetchSeq) return;
			// v42: the old cursor belongs to the previous query; with it kept, "load more"
			// would page the new filter from the old one's position.
			page.update((p) => ({
				...p,
				loading: false,
				nextCursor: null,
				error: { err }
			}));
		}
	}

	async function loadMore(): Promise<void> {
		const current = get(page);
		if (current.nextCursor === null || current.loadingMore) return;
		const f = get(filters);
		const seq = pageFetchSeq;
		page.update((p) => ({ ...p, loadingMore: true, moreError: null }));
		try {
			if (f.scope === 'jobs') {
				const startedAt = countMoveSeq;
				const result: JobsPage = await api.listJobsPage({
					...currentQueryParams(),
					status: f.status.length ? f.status : undefined,
					cursor: current.nextCursor
				});
				if (seq !== pageFetchSeq) return;
				page.update((p) => ({
					...p,
					items: [...p.items, ...result.items],
					nextCursor: result.next_cursor,
					totalEstimate: result.total_estimate,
					// v62 (F2): a move applied while this page was on its way stays applied.
					countsByStatus: settleJobCounts(result, startedAt, p.countsByStatus),
					loadingMore: false,
					// v42: "load more" is how a failed load-more is retried, so a success clears it.
					moreError: null
				}));
			} else {
				const result = await api.listTracksPage({
					...currentQueryParams(),
					status: f.status.length ? f.status : undefined,
					state: f.state.length ? f.state : undefined,
					cursor: current.nextCursor
				});
				if (seq !== pageFetchSeq) return;
				page.update((p) => ({
					...p,
					items: [...p.items, ...result.items],
					nextCursor: result.next_cursor,
					// countsByState deliberately not taken from a later page: it's the same
					// set's counts, and this (older) read could land after a fresher
					// refreshTrackCounts.
					loadingMore: false,
					moreError: null
				}));
			}
		} catch (err) {
			if (seq !== pageFetchSeq) return;
			page.update((p) => ({
				...p,
				loadingMore: false,
				moreError: { err }
			}));
		}
	}

	/** Merges a filter patch and reloads -- the sole entry point QueueControls uses, so a
	 * scope switch resets the axis (status/state) that means nothing in the new scope
	 * rather than silently carrying over a token the other scope's endpoint would 400 on. */
	function setFilters(patch: Partial<Filters>): void {
		filters.update((f) => {
			const next = { ...f, ...patch };
			if (patch.scope !== undefined && patch.scope !== f.scope) {
				next.status = [];
				next.state = [];
				next.sort = 'created_at';
				next.dir = 'desc';
			}
			return next;
		});
		reloadPage();
	}

	/** Bumps a job's expanded-fetch sequence without starting a new fetch -- makes any
	 * already-in-flight `loadExpandedTracks`/`loadMoreExpandedTracks` call for this job a
	 * guaranteed no-op on resolve. Collapsing a row (or clearing the whole map on a scope
	 * switch) must call this, or a slow/stale response for a job the user already closed
	 * can land afterward and silently re-open it. */
	function invalidateExpandedFetch(jobId: string): void {
		expandedFetchSeq[jobId] = (expandedFetchSeq[jobId] ?? 0) + 1;
	}

	function setView(value: View): void {
		view = value;
		storeEpoch++;
		forgetLaneLookups();
		for (const jobId of Object.keys(expandedFetchSeq)) invalidateExpandedFetch(jobId);
		expanded.set({});
		incoming.set({});
		clearAllLiveRemovalTimers();
		liveActive.set({});
		clearLiveTouches();
		// v62: the counts and the refreshes still owed are the old scope's.
		forgetJobCounts();
		failedRowRefreshes.clear();
		failedJobEvents.clear();
		// No fetch here (v34.2): the caller reconnects the stream under the new scope, and
		// its `onopen` resyncs. Until then nothing from the old scope may show or land:
		// invalidate in-flight page and hydration fetches and blank the page.
		pageFetchSeq++;
		liveHydrateSeq++;
		page.set({ ...EMPTY_PAGE, loading: true });
	}

	/** v42: bumps on every reset() (logout or session expiry), so a caller's pending
	 * deferred write (QueueControls' search debounce) can tell its session is gone. */
	let resetCount = 0;
	function getResetCount(): number {
		return resetCount;
	}

	function getView(): View {
		return view;
	}

	function setViewer(email: string | null): void {
		viewerEmail = email?.toLowerCase() ?? null;
	}

	/** Wipes every accumulated row back to empty and invalidates any in-flight fetch, so a
	 * stale response landing after a logout can never repopulate the store. `queue` is a
	 * module-level singleton (survives SvelteKit's client-side `goto` navigation, which
	 * never reloads the page) -- without this, a same-tab logout(A) -> login(B) leaves A's
	 * jobs/tracks sitting in `page`/`expanded`/`liveActive`/`incoming` until B's own
	 * post-mount `reload()` resolves and replaces them, a real window where B's freshly
	 * mounted dashboard renders A's rows. Call this on logout, before the next identity's
	 * session can start writing to these stores. */
	function reset(): void {
		resetCount++;
		clearTimeout(trackCountsTimer);
		pageFetchSeq++;
		liveHydrateSeq++;
		storeEpoch++;
		for (const jobId of Object.keys(expandedFetchSeq)) invalidateExpandedFetch(jobId);
		view = 'mine';
		viewerEmail = null;
		forgetLaneLookups();
		filters.set({ ...DEFAULT_FILTERS });
		page.set({ ...EMPTY_PAGE });
		expanded.set({});
		incoming.set({});
		clearAllLiveRemovalTimers();
		liveActive.set({});
		clearLiveTouches();
		forgetJobCounts();
		failedRowRefreshes.clear();
		failedJobEvents.clear();
		clearProgress();
		// v43: a question still open on screen was asked for the previous identity.
		dismissConfirm();
		clearRowNotices();
		// v45: the lists' remembered rows and a pending `g` chord or open help belong to the
		// previous identity too.
		resetLists();
		resetKeyboard();
	}

	function toggleExpand(jobId: string): void {
		const current = get(expanded);
		if (current[jobId]) {
			invalidateExpandedFetch(jobId);
			const { [jobId]: _drop, ...rest } = current;
			expanded.set(rest);
			return;
		}
		expanded.update((e) => ({ ...e, [jobId]: newExpandedJob() }));
		loadExpandedTracks(jobId);
	}

	function isExpanded(jobId: string): boolean {
		return jobId in get(expanded);
	}

	async function loadExpandedTracks(jobId: string): Promise<void> {
		const seq = (expandedFetchSeq[jobId] ?? 0) + 1;
		expandedFetchSeq[jobId] = seq;
		expanded.update((e) => ({
			...e,
			[jobId]: { ...(e[jobId] ?? newExpandedJob()), loading: true, error: null }
		}));
		try {
			const result: JobTracksPage = await api.listJobTracksPage(jobId);
			if (expandedFetchSeq[jobId] !== seq) return;
			expanded.update((e) => ({
				...e,
				[jobId]: {
					items: result.items,
					nextCursor: result.next_cursor,
					countsByState: result.counts_by_state,
					loading: false,
					loadingMore: false,
					error: null,
					rereadFailed: false
				}
			}));
		} catch (err) {
			if (expandedFetchSeq[jobId] !== seq) return;
			expanded.update((e) => ({
				...e,
				[jobId]: {
					...(e[jobId] ?? newExpandedJob()),
					loading: false,
					error: { err },
					rereadFailed: true
				}
			}));
		}
	}

	async function loadMoreExpandedTracks(jobId: string): Promise<void> {
		const current = get(expanded)[jobId];
		if (!current || current.nextCursor === null || current.loadingMore) return;
		const seq = expandedFetchSeq[jobId];
		// v41: a retry clears the last failure, which JobTrackList shows beside the button.
		expanded.update((e) => ({ ...e, [jobId]: { ...e[jobId], loadingMore: true, error: null } }));
		try {
			const result: JobTracksPage = await api.listJobTracksPage(jobId, {
				cursor: current.nextCursor
			});
			if (expandedFetchSeq[jobId] !== seq) return;
			expanded.update((e) => ({
				...e,
				[jobId]: {
					...e[jobId],
					items: [...e[jobId].items, ...result.items],
					nextCursor: result.next_cursor,
					countsByState: result.counts_by_state,
					loadingMore: false
				}
			}));
		} catch (err) {
			if (expandedFetchSeq[jobId] !== seq) return;
			expanded.update((e) => ({
				...e,
				[jobId]: {
					...e[jobId],
					loadingMore: false,
					error: { err }
				}
			}));
		}
	}

	/** Optimistic insert right after a successful `POST /api/jobs`, so the new job is
	 * visible immediately rather than waiting for its own `expanding` SSE echo. Only ever
	 * needs the incoming overlay -- a brand-new job is essentially never on the current
	 * page (it sorts last under the default created_at-desc... actually first; either way
	 * it may not match the active filters, e.g. an archived-only view), so patching `page`
	 * directly would be wrong more often than right. */
	function addJob(job: Job): void {
		// v54: the others view leaves the viewer's own jobs out, a submit or retry included,
		// even one that resolved after a switch into it.
		if (view === 'others') return;
		touchIncoming(job.id);
		incoming.update((current) => ({ ...current, [job.id]: job }));
	}

	/** Whether `job` belongs in the currently-loaded page under the active filters --
	 * `includeArchived`/`status` are exact, since both live directly on `Job`. `q` (full-
	 * text search) is deliberately not checked here: `search.job_matches()` (backend) also
	 * matches on the job's *tracks*, which this store never holds for a job it hasn't
	 * fetched tracks for, so a caller needing to honor an active `q` must treat "can't
	 * tell" as its own case rather than trusting this to cover it. */
	function jobMatchesFilters(job: Job, f: Filters): boolean {
		if (!f.includeArchived && job.archived_at !== null) return false;
		if (f.status.length > 0 && !f.status.includes(api.statusKey(job.status))) return false;
		return true;
	}

	/** The value `job` sorts by under a given `sort` field, mirroring
	 * `job_listing._sort_value` (backend) for every field this store can compute from a
	 * single `Job` object. `next_retry` is deliberately absent: it's `next_retry_at`,
	 * derived server-side from a track's `scheduled_at` and never returned on `Job` at all
	 * -- a caller sorting by it can't place a row correctly from this alone and must fall
	 * back to a reload instead of calling this. */
	function jobSortValue(job: Job, sort: string): number | string {
		switch (sort) {
			case 'title':
				return job.title;
			case 'status':
				return api.STATUS_TOKENS.indexOf(api.statusKey(job.status));
			case 'track_count':
				return Object.values(job.track_counts).reduce((sum, n) => sum + n, 0);
			default:
				return new Date(job.created_at).getTime();
		}
	}

	/** Where `job` belongs among `items` (already in `sort`/`dir` order) -- a linear scan
	 * against the loaded window only, since that's all this store has; a sort position
	 * relative to rows on a not-yet-fetched page can't be known any more precisely than
	 * the real backend query already guarantees once that page is actually loaded. */
	function jobInsertIndex(items: PageItem[], job: Job, sort: string, dir: 'asc' | 'desc'): number {
		const value = jobSortValue(job, sort);
		const descending = dir === 'desc';
		for (let i = 0; i < items.length; i++) {
			const otherValue = jobSortValue(items[i] as Job, sort);
			const belongsBefore = descending ? value > otherValue : value < otherValue;
			if (belongsBefore) return i;
		}
		return items.length;
	}

	/** Patches a job already on the page in place, and -- only when `allowInsert` is true
	 * -- inserts it if it's missing. `allowInsert` must stay opt-in: `applyJobEvent` below
	 * runs for *every* `job.state` event this session's SSE channel carries, which is every
	 * job change the owning user makes anywhere (this tab, another tab/device, an admin
	 * acting on it, `beat`'s retention auto-archive sweep -- see `cancel_job`
	 * (`backend/app/routers/jobs.py`) publishing to the job's *owner*, not the acting
	 * session), not only ones for a job this store has ever seen before. A job sitting
	 * beyond the currently-loaded page window (rank 50 in a 20-per-page list, say) that
	 * merely changes state is *not* new -- it was already counted in the original
	 * `totalEstimate`/`countsByStatus` snapshot, and its correct position in the full
	 * (mostly unloaded) ordering could be anywhere, not just the tail. Blindly inserting it
	 * here would double-count it and could still collide with `loadMore()` the same way
	 * described below. The only two call sites that pass `allowInsert: true` are ones that
	 * know for certain this job is (or just was) one this store is actively tracking as new
	 * -- a job leaving the `incoming` overlay (`applyJobEvent`, gated on `wasIncoming`), and
	 * this session's own `cancelJob` (reachable while a job is still `expanding` straight
	 * from `IncomingJobs`). Without this gate at all, a brand-new job vanished from both the
	 * overlay (removed by the caller) and the page (never inserted) until a full reload --
	 * the original production bug this fixes.
	 *
	 * Insertion itself: `jobMatchesFilters` can't resolve an active `q`, and
	 * `jobSortValue`/`jobInsertIndex` can't place a `next_retry` sort -- both fall back to
	 * `scheduleReload()` rather than guessing, the same escape hatch `applyOwnArchiveAction`'s
	 * bulk path already uses. Inserting strictly before an already-loaded row can never
	 * duplicate a later page: that row's sort value is strictly before `p.nextCursor`'s own
	 * (whatever produced it), so nothing about a not-yet-fetched page changes. Appending at
	 * the *tail* is a different case -- if `p.nextCursor` is non-null, a real page beyond
	 * this one still exists, keyed off the old last row's own (sort value, id) tuple
	 * (`pagination.apply_cursor`, backend), which knows nothing about this brand-new job. A
	 * tie or a value after that row is exactly what the server's own "everything after the
	 * cursor" condition matches, so `loadMore()` (which concatenates with no id dedup) can
	 * legitimately fetch this same job again from the server and duplicate it. Only safe
	 * when there's nothing left to fetch (`p.nextCursor === null`); otherwise fall back to
	 * `scheduleReload()` the same as the two cases above. */
	function patchPageJob(job: Job, opts: { allowInsert?: boolean } = {}): void {
		const f = get(filters);
		if (f.scope !== 'jobs') return;
		page.update((p) => {
			const idx = p.items.findIndex((i) => i.id === job.id);
			if (idx !== -1) {
				const items = [...p.items];
				const from = api.statusKey((items[idx] as Job).status);
				const to = api.statusKey(job.status);
				items[idx] = job;
				if (from === to) return { ...p, items };
				// v40.2: the row changed state chip (active -> settled, a cancel), so its
				// count moves with it. v62 (F1): unless a `job.status` event speaks for the job
				// (it moved the count already, and this answer may be older than it).
				return {
					...p,
					items,
					countsByStatus: moveCountFromRow(p.countsByStatus, job.id, from, to)
				};
			}
			if (!opts.allowInsert) return p;
			// v54: the others view leaves the viewer's own jobs out, whatever path brings one
			// here (a cancel that resolved after a switch into it, say).
			if (view === 'others' && isViewersJob(job)) return p;
			// `expanding`/`failed` belong only in the `incoming` overlay (the same check
			// `applyJobEvent` uses to decide overlay membership) -- a zero-track job has no
			// track-derived title yet (or, for `failed`, never will), so inserting it here
			// on a real SSE echo of its *own* `expanding` state (confirmed happening in
			// practice, not just a hypothetical) would sort it by its raw `source_url`
			// under a title/track_count sort. That position would then be permanently
			// wrong: once a row exists, the idx !== -1 branch above only ever patches it in
			// place and never re-sorts it, so a later `expanded` event with the real title
			// would update the text but never move the row.
			if (job.state === 'expanding' || job.state === 'failed') return p;
			if (!jobMatchesFilters(job, f)) return p;
			if (f.q || f.sort === 'next_retry') {
				scheduleReload();
				return p;
			}
			const items = [...p.items];
			const insertAt = jobInsertIndex(items, job, f.sort, f.dir);
			if (insertAt === items.length && p.nextCursor !== null) {
				scheduleReload();
				return p;
			}
			items.splice(insertAt, 0, job);
			const key = api.statusKey(job.status);
			// v62 (F1): a job its creation event already counted (`expanding`, from none) moves
			// from there instead of being counted twice.
			const countsByStatus =
				job.id in countedJobStatus
					? moveCountFromRow(p.countsByStatus, job.id, countedJobStatus[job.id], key)
					: shiftCount(p.countsByStatus, null, key);
			countedJobStatus[job.id] = countedJobStatus[job.id] ?? key;
			return {
				...p,
				items,
				totalEstimate: p.totalEstimate + 1,
				countsByStatus
			};
		});
	}

	async function cancelJob(jobId: string): Promise<void> {
		const epoch = storeEpoch;
		const job = await api.cancelJob(jobId);
		// The cancel itself happened; only its local patch is dropped if the identity or
		// scope changed meanwhile -- `allowInsert` below must never insert into the new one.
		if (epoch !== storeEpoch) return;
		// `allowInsert: true` -- this is always a job the acting session could already see
		// somewhere (either `IncomingJobs`, still `expanding`, or an in-page `JobRow`,
		// already `idx !== -1` and so unaffected either way), never an arbitrary
		// off-page job, so promoting it onto the page here is always legitimate.
		patchPageJob(job, { allowInsert: true });
		touchIncoming(jobId);
		incoming.update((current) => {
			const { [jobId]: _drop, ...rest } = current;
			return rest;
		});
		if (isExpanded(jobId)) await loadExpandedTracks(jobId);
	}

	async function bumpJob(jobId: string): Promise<void> {
		patchPageJob(await api.bumpJob(jobId));
	}

	async function setJobPriority(jobId: string, priority: number): Promise<void> {
		patchPageJob(await api.setJobPriority(jobId, priority));
	}

	// v63: the row is patched from each action's own answer, as bump's is.
	async function setJobWatch(jobId: string, intervalHours: number | null): Promise<api.Job> {
		const job = await api.setJobWatch(jobId, intervalHours);
		patchPageJob(job);
		return job;
	}

	async function reexpandJob(jobId: string): Promise<void> {
		patchPageJob(await api.reexpandJob(jobId));
	}

	async function retryFailedTracks(
		jobId: string,
		includeNotFound = false
	): Promise<api.RetryFailedResult> {
		const result = await api.retryFailedTracks(jobId, includeNotFound);
		patchPageJob(result.job);
		return result;
	}

	/** "Clear log" (`allSettled`) or a single job's archive button -- *this session's own*
	 * action, straight from its direct HTTP response. On success, a job that no longer
	 * matches the active `includeArchived` filter is dropped from view; one that still
	 * matches (the "archived toggle already on" case) is patched in place -- either way,
	 * no reload, per the plan's explicit "leaves the default view live" requirement.
	 *
	 * `archive_jobs`/`unarchive_jobs` (backend) also publish a `job.state` SSE event
	 * (`archived: true/false`) for every job touched, including an ordinary single-job
	 * action, and this session's own already-open stream receives that echo too -- and
	 * can receive and process it *before* this function's own direct-response call runs,
	 * since the backend commits and starts publishing before the HTTP response finishes
	 * writing back (confirmed via a real-stack Playwright run measuring actual request
	 * timing, not assumed). This function is the only caller with the complete,
	 * trustworthy id list for an action, so it's the only place that decides "patch
	 * precisely" vs. "bulk reload beyond the loaded page" -- but that decision alone
	 * can't tell "this id is missing because it's genuinely part of a bulk action beyond
	 * this page" apart from "this id is missing because the echo already removed it,
	 * correctly, moments before I got here." `recentlyEchoRemovedArchiveIds` closes that
	 * gap: `patchArchivedFlagFromEvent` marks an id there when *it* does a removal, and
	 * this function treats a marked id as already accounted for rather than a sign of an
	 * unloaded bulk job (see docs/GOTCHAS.md's v20 entry for the five-round history behind
	 * this exact interaction). */
	async function archiveJobs(opts: { jobIds?: string[]; allSettled?: boolean }): Promise<string[]> {
		const result = await api.archiveJobs(opts);
		applyOwnArchiveAction(result.archived_ids, true);
		return result.archived_ids;
	}

	async function unarchiveJobs(jobIds: string[]): Promise<string[]> {
		const result = await api.unarchiveJobs(jobIds);
		applyOwnArchiveAction(result.unarchived_ids, false);
		return result.unarchived_ids;
	}

	// Shared "don't guess, ask the server" escape hatch for anywhere a precise local patch
	// isn't possible: `archive_jobs` (backend) publishes one SSE event *per archived job*,
	// individually -- for the "clear log" bulk case, that's potentially dozens of separate
	// messages for one click, so debouncing collapses a reload that might otherwise seem
	// needed once per message into the one reload actually needed (the same pattern
	// `scheduleJobRefresh`/`flushJobRefreshes` already uses for the analogous per-track
	// -event flood). `patchPageJob` below reuses it for the two cases it can't resolve
	// from the `Job` object alone (an active search query, a `next_retry` sort).
	let pendingReloadTimer: ReturnType<typeof setTimeout> | undefined;
	function scheduleReload(): void {
		clearTimeout(pendingReloadTimer);
		pendingReloadTimer = setTimeout(reloadPage, 300);
	}

	// Ids `patchArchivedFlagFromEvent` has already removed from view (and already
	// decremented counts for) via an SSE echo that arrived before this action's own
	// direct HTTP response did. `applyOwnArchiveAction` consumes an entry here instead of
	// treating that id as evidence of an unloaded bulk job -- the entry is removed the
	// moment it's consumed, and the short timeout is only a safety net against a leaked
	// entry if `applyOwnArchiveAction` is somehow never called for it (it always is, in
	// practice, since it's this store's own action that caused the echo in the first
	// place).
	const recentlyEchoRemovedArchiveIds = new Set<string>();

	function applyOwnArchiveAction(ids: string[], archived: boolean): void {
		if (ids.length === 0) return;
		const idSet = new Set(ids);
		const f = get(filters);
		if (f.scope !== 'jobs') return;

		if (f.includeArchived) {
			page.update((p) => ({
				...p,
				items: p.items.map((i) =>
					idSet.has(i.id)
						? { ...(i as Job), archived_at: archived ? new Date().toISOString() : null }
						: i
				)
			}));
			return;
		}

		// A job leaving view under the current (non-archived) filter also leaves the
		// status-bucket it was counted under -- countsByStatus/totalEstimate are
		// themselves scoped by include_archived server-side (job_listing.py builds them
		// from the same archived-filtered base query), so an archived-away row must be
		// subtracted from both here, not just removed from `items`, or the state-filter
		// chip counts drift from what's actually rendered until the next reload.
		const current = get(page);
		const removed = current.items.filter((i) => idSet.has(i.id)) as Job[];
		let alreadyHandledByEcho = 0;
		for (const id of ids) {
			const key = `${archived}:${id}`;
			if (recentlyEchoRemovedArchiveIds.has(key)) {
				recentlyEchoRemovedArchiveIds.delete(key);
				alreadyHandledByEcho++;
			}
		}
		if (removed.length + alreadyHandledByEcho < ids.length) {
			// The "clear log" bulk action (`all_settled: true`) archives every eligible
			// job for the user, not just whatever's on the currently loaded page
			// (`archive.archive_jobs`'s whole reason to exist) -- `ids` can therefore
			// contain jobs this store has no local record of, and there's no way to know
			// which status bucket an unloaded job belonged to well enough to decrement it
			// precisely. A single job's archive/unarchive button never hits this branch
			// (the clicked row is always already loaded, or already accounted for via
			// `alreadyHandledByEcho`); only the bulk path can.
			scheduleReload();
			return;
		}

		for (const job of removed) invalidateExpandedFetch(job.id);
		// A row leaving view this way must also stop being "expanded" -- otherwise
		// toggling the archived filter back on later re-shows it already-open with
		// whatever track snapshot was last fetched before it was archived, instead of a
		// fresh one.
		expanded.update((e) => {
			if (!removed.some((job) => job.id in e)) return e;
			const next = { ...e };
			for (const job of removed) delete next[job.id];
			return next;
		});

		// Only `removed` (jobs still actually present in `p.items`) need their counts
		// decremented here -- an id accounted for via `alreadyHandledByEcho` already had
		// its bucket decremented by `patchArchivedFlagFromEvent` itself.
		const countsByStatus = { ...current.countsByStatus };
		for (const job of removed) {
			const key = uncountJob(job.id, api.statusKey(job.status));
			countsByStatus[key] = Math.max(0, (countsByStatus[key] ?? 0) - 1);
		}
		page.update((p) => ({
			...p,
			items: p.items.filter((i) => !idSet.has(i.id)),
			totalEstimate: Math.max(0, p.totalEstimate - removed.length),
			countsByStatus
		}));
	}

	/** The SSE echo of an archive/unarchive action -- this session's own, or (v17's admin
	 * all-users pattern-subscribe aside) nobody else's, since jobs are per-user. Genuinely
	 * idempotent: safe to call any number of times, in any order relative to
	 * `applyOwnArchiveAction`, because it only ever acts when the currently-loaded row's
	 * `archived_at` doesn't already match the event, and records what it did (via
	 * `recentlyEchoRemovedArchiveIds`) so `applyOwnArchiveAction` can recognize its own
	 * action's effect already happened rather than mistaking the row's absence for an
	 * unloaded bulk job. A *different* tab of the same user archiving a job leaves this
	 * one's counts briefly stale until its own next reload/filter-change -- an accepted,
	 * narrow trade, not something this function tries to solve too. */
	function patchArchivedFlagFromEvent(jobId: string, archived: boolean): void {
		const f = get(filters);
		if (f.scope !== 'jobs') return;
		const current = get(page);
		const existing = current.items.find((i) => i.id === jobId) as Job | undefined;
		if (!existing || (existing.archived_at !== null) === archived) return;

		if (f.includeArchived) {
			page.update((p) => ({
				...p,
				items: p.items.map((i) =>
					i.id === jobId
						? { ...(i as Job), archived_at: archived ? new Date().toISOString() : null }
						: i
				)
			}));
			return;
		}

		invalidateExpandedFetch(jobId);
		expanded.update((e) => {
			if (!(jobId in e)) return e;
			const next = { ...e };
			delete next[jobId];
			return next;
		});
		const key = uncountJob(jobId, api.statusKey(existing.status));
		page.update((p) => ({
			...p,
			items: p.items.filter((i) => i.id !== jobId),
			totalEstimate: Math.max(0, p.totalEstimate - 1),
			countsByStatus: {
				...p.countsByStatus,
				[key]: Math.max(0, (p.countsByStatus[key] ?? 0) - 1)
			}
		}));

		const claimKey = `${archived}:${jobId}`;
		recentlyEchoRemovedArchiveIds.add(claimKey);
		setTimeout(() => recentlyEchoRemovedArchiveIds.delete(claimKey), 3000);
	}

	async function cancelTrack(trackId: string, jobId?: string): Promise<void> {
		const track = await api.cancelTrack(trackId);
		applyTrackPatch(track, jobId);
	}

	/** Returns whether the retry is held behind the global breaker, so the caller can
	 * surface that precedence to the user rather than leaving a silent no-op. */
	async function retryTrack(trackId: string, jobId?: string): Promise<{ breakerHeld: boolean }> {
		const { breaker_held, ...track } = await api.retryTrack(trackId);
		applyTrackPatch(track, jobId);
		return { breakerHeld: breaker_held };
	}

	function applyTrackPatch(track: Track, jobId?: string): void {
		const owningJobId = jobId ?? track.job_id;
		if (isExpanded(owningJobId)) {
			expanded.update((e) => {
				const job = e[owningJobId];
				if (!job) return e;
				const idx = job.items.findIndex((t) => t.id === track.id);
				if (idx === -1) return e;
				const items = [...job.items];
				items[idx] = { ...items[idx], ...track };
				return { ...e, [owningJobId]: { ...job, items } };
			});
		}
		page.update((p) => {
			if (get(filters).scope !== 'tracks') return p;
			const idx = p.items.findIndex((i) => i.id === track.id);
			if (idx === -1) return p;
			const items = [...p.items];
			items[idx] = { ...(items[idx] as LiveTrackWithJob), ...track };
			return { ...p, items };
		});
		scheduleJobRefresh(owningJobId);
	}

	function findCachedTrackMeta(trackId: string): Track | undefined {
		const tracksScope = get(page).items;
		for (const item of tracksScope) {
			if (isTrackItem(item) && item.id === trackId) return item;
		}
		for (const job of Object.values(get(expanded))) {
			const found = job.items.find((t) => t.id === trackId);
			if (found) return found;
		}
		return undefined;
	}

	function applyTrackEvent(event: Extract<StreamEvent, { type: 'track.state' }>): void {
		touchLiveTrack(event.track_id);
		// Coarse-vs-fine: only a genuine state change (including "first time seen") is
		// worth a job-row refresh -- a same-state progress-percent tick is not.
		if (lastKnownTrackState[event.track_id] !== event.state) {
			lastKnownTrackState[event.track_id] = event.state;
			scheduleJobRefresh(event.job_id);
		}

		if (event.state !== 'downloading') forgetProgress(event.track_id);
		let ownerUnknown = false;
		liveActive.update((current) => {
			if (event.state !== 'downloading') {
				if (!(event.track_id in current)) return current;
				const existing = current[event.track_id];
				// A truly terminal state is never coming back -- drop it immediately, no
				// grace window to wait out. Must check the INCOMING event's state, not
				// existing.state: existing still holds the pre-event value (typically
				// 'downloading'), so checking it here would never match on the exact
				// transition that matters most (downloading -> completed) and every
				// finished/cancelled download would sit in the Waterfall at its last
				// progress reading for the full grace window instead of vanishing right
				// away -- caught by a fresh-eyes review, reproducing the very glitch this
				// version fixes in a new shape. v40.2: `lookup_failed` ends its lane too.
				if (LANE_ENDING_STATES.has(event.state)) {
					clearLiveRemovalTimer(event.track_id);
					const { [event.track_id]: _drop, ...rest } = current;
					return rest;
				}
				scheduleLiveRemoval(event.track_id);
				const next: LiveTrack = { ...existing, state: event.state };
				if (event.scheduled_at !== undefined) next.scheduled_at = event.scheduled_at;
				if (event.error !== undefined) next.last_error = event.error;
				if (event.attempt_count !== undefined) next.attempt_count = event.attempt_count;
				if (event.attempts_made !== undefined) next.attempts_made = event.attempts_made;
				if (event.failure_count !== undefined) next.failure_count = event.failure_count;
				return { ...current, [event.track_id]: next };
			}
			clearLiveRemovalTimer(event.track_id);
			const existing = current[event.track_id];
			if (existing && TRULY_TERMINAL_STATES.has(existing.state)) return current;
			// v23: the event itself carries title/artists/album now (events.py's
			// publish_track_event, backed by the same song_json the worker already has
			// loaded) -- prefer that over findCachedTrackMeta, which only ever knew about
			// rows the browser had separately fetched via REST. Still fall back to the
			// cache for an event published before this field existed or a call site with
			// nothing to offer, and still re-apply on every update (not just at creation)
			// so a first event that happened to lack metadata doesn't permanently freeze
			// this track as unknown once a later one supplies it.
			// A lane that comes back (a retry hours later) is placed afresh.
			if (!existing || existing.state !== 'downloading') lanesLookedUp.delete(event.track_id);
			const seed = existing ?? findCachedTrackMeta(event.track_id);
			const base: LiveTrack = existing ?? {
				id: event.track_id,
				job_id: event.job_id,
				state: event.state,
				title: event.title ?? seed?.title ?? null,
				artists: event.artists ?? seed?.artists ?? null,
				album: event.album ?? seed?.album ?? null,
				spotify_track_id: seed?.spotify_track_id ?? '',
				attempt_count: seed?.attempt_count ?? 0,
				attempts_made: seed?.attempts_made ?? 0,
				failure_count: seed?.failure_count ?? 0,
				scheduled_at: null,
				last_error: null,
				last_error_type: null,
				mine: viewSaysMine()
			};
			const next: LiveTrack = {
				...base,
				state: event.state,
				progress: event.progress ?? base.progress,
				title: event.title ?? base.title,
				artists: event.artists ?? base.artists,
				album: event.album ?? base.album
			};
			if (event.scheduled_at !== undefined) next.scheduled_at = event.scheduled_at;
			if (event.error !== undefined) next.last_error = event.error;
			if (event.attempt_count !== undefined) next.attempt_count = event.attempt_count;
			if (event.attempts_made !== undefined) next.attempts_made = event.attempts_made;
			if (event.failure_count !== undefined) next.failure_count = event.failure_count;
			if (event.download_started_at !== undefined) {
				// v62 (F10): a new run's first event: the old run's last tick isn't this one's.
				if (next.download_started_at !== event.download_started_at && event.progress === undefined)
					next.progress = undefined;
				next.download_started_at = event.download_started_at;
			}
			if (next.progress !== undefined && next.download_started_at) {
				rememberProgress(event.track_id, next.progress, next.download_started_at);
			}
			ownerUnknown =
				view !== 'mine' &&
				(next.mine === undefined || next.owner === undefined) &&
				!lanesLookedUp.has(event.track_id);
			return { ...current, [event.track_id]: next };
		});
		// v54 (U1): an `all`/`others` lane the event can't place (its payload names no owner).
		if (ownerUnknown) scheduleLaneOwners();

		const patchOne = <T extends Track>(items: T[]): T[] => {
			const idx = items.findIndex((t) => t.id === event.track_id);
			if (idx === -1) return items;
			const existing = items[idx];
			if (TRULY_TERMINAL_STATES.has(existing.state)) {
				// v55 (E6, delimited): a mid-download cancel's own event from the worker carries
				// the counters its attempt row moved, and arrives after the API's counter-less
				// `cancelled`, so a cancelled row takes those; nothing else, from nothing else.
				if (existing.state !== 'cancelled' || event.state !== 'cancelled') return items;
				const counted = { ...existing } as T;
				if (event.attempt_count !== undefined) counted.attempt_count = event.attempt_count;
				if (event.attempts_made !== undefined) counted.attempts_made = event.attempts_made;
				if (event.failure_count !== undefined) counted.failure_count = event.failure_count;
				const copy = [...items];
				copy[idx] = counted;
				return copy;
			}
			const next = { ...existing, state: event.state } as T;
			if (event.scheduled_at !== undefined) next.scheduled_at = event.scheduled_at;
			if (event.error !== undefined) next.last_error = event.error;
			if (event.attempt_count !== undefined) next.attempt_count = event.attempt_count;
			if (event.attempts_made !== undefined) next.attempts_made = event.attempts_made;
			if (event.failure_count !== undefined) next.failure_count = event.failure_count;
			if (event.progress !== undefined) (next as LiveTrack).progress = event.progress;
			const copy = [...items];
			copy[idx] = next;
			return copy;
		};

		if (isExpanded(event.job_id)) {
			expanded.update((e) => {
				const job = e[event.job_id];
				if (!job) return e;
				return { ...e, [event.job_id]: { ...job, items: patchOne(job.items) } };
			});
		}
		page.update((p) => {
			if (get(filters).scope !== 'tracks') return p;
			return { ...p, items: patchOne(p.items as LiveTrackWithJob[]) };
		});
	}

	/** Unlike `track.state`, a job.state event has no high-frequency flood equivalent to a
	 * downloading track's progress ticks (v10's ladder/breaker are the only thing that
	 * repeatedly touches a track's state without ever touching its parent job's), so this
	 * fetches the fresh row immediately rather than going through the debounced
	 * `scheduleJobRefresh` path -- and needs the fetch either way, since the event itself
	 * carries no title/track_counts/priority to populate the incoming overlay with. */
	async function applyJobEvent(event: Extract<StreamEvent, { type: 'job.state' }>): Promise<void> {
		// Stamped on arrival, not after the fetch below resolves -- a hydration already in
		// flight when this event lands may resolve before that fetch does, and must not
		// apply its (older) snapshot of this job in the meantime.
		touchIncoming(event.job_id);
		// v35 (g): an archive/unarchive (from another tab, an admin or the retention sweep)
		// changes which tracks the Tracks scope's chips count without any track event.
		scheduleTrackCountsRefresh();
		const epoch = storeEpoch;
		if (event.archived !== undefined) {
			// v62: a job off the page archived or brought back elsewhere (another tab, the
			// retention sweep) changes which jobs the chips count; only a re-read can say how
			// (review round 2).
			if (get(filters).scope === 'jobs' && !get(page).items.some((i) => i.id === event.job_id)) {
				delete countedJobStatus[event.job_id];
				scheduleJobCountsRefresh();
			}
			patchArchivedFlagFromEvent(event.job_id, event.archived);
		}

		let job: Job;
		try {
			job = await api.getJob(event.job_id);
		} catch (err) {
			if (epoch !== storeEpoch) return;
			// v62 (F3): anything but a 404 says nothing about the job: keep it where it is
			// and apply this event again on the next one (the newest event per job wins).
			if (!isGone(err)) {
				// v63: the newest event wins, but a track reload a parked one owed is kept.
				const parked = failedJobEvents.get(event.job_id);
				failedJobEvents.set(
					event.job_id,
					parked && !parked.watch && event.watch ? { ...event, watch: undefined } : event
				);
				return;
			}
			// 404 (deleted, or this session lost visibility) -- drop it from view everywhere.
			incoming.update((current) => {
				const { [event.job_id]: _drop, ...rest } = current;
				return rest;
			});
			dropPageJob(event.job_id);
			return;
		}

		// Read before mutating: whether this store was tracking `job` as new (in
		// `incoming`) is what tells `patchPageJob` whether inserting it is legitimate.
		// This event fires for *every* state change on *every* job the owning user's SSE
		// channel carries -- another tab/device acting on it, an admin, `beat`'s retention
		// sweep -- not only ones this store has ever seen before, so `allowInsert` must
		// stay narrowly scoped to "was actually in the overlay a moment ago", never a bare
		// `idx === -1`.
		// A reset (logout) or scope switch while the fetch was in flight: this row belongs
		// to the previous identity/scope and must not land in the new one's stores.
		if (epoch !== storeEpoch) return;
		// Answered: an older failed event for this job has nothing left to add (review round 2),
		// but a track reload it owed (v63: it wasn't watch-only).
		const parked = failedJobEvents.get(event.job_id);
		const reloadTracks = !event.watch || (parked !== undefined && !parked.watch);
		failedJobEvents.delete(event.job_id);
		const wasIncoming = event.job_id in get(incoming);

		// Same membership rule as `hydrateLive`'s snapshot (`include_archived` off), so a
		// job "clear log" archives leaves the overlay live, not only on the next reload.
		if ((job.state === 'expanding' || job.state === 'failed') && job.archived_at === null) {
			incoming.update((current) => ({ ...current, [job.id]: job }));
		} else {
			incoming.update((current) => {
				const { [job.id]: _drop, ...rest } = current;
				return rest;
			});
		}
		patchPageJob(job, { allowInsert: wasIncoming });
		// v63: a watch-only event (`watch`) leaves an open job's loaded pages as they are.
		if (isExpanded(event.job_id) && event.state === 'expanded' && reloadTracks) {
			await loadExpandedTracks(event.job_id);
		}
	}

	async function applyEvent(event: StreamEvent): Promise<void> {
		// v62 (F3): the stream is delivering again, so what failed before is asked for again.
		if (event.type !== 'library.progress' && event.type !== 'session.revoked') scheduleRetries();
		if (event.type === 'track.state') {
			applyTrackEvent(event);
		} else if (event.type === 'job.state') {
			await applyJobEvent(event);
		} else if (event.type === 'job.status') {
			applyJobStatusEvent(event);
		} else if (event.type === 'session.revoked') {
			// v69 (revoke block): this user's address was taken off the allowlist. The layout's
			// session-ended path signs the tab out (and the other tabs with it), saying why; it
			// resets this store once the page is gone, as it does for any 401.
			// v74: `account_suspended` when vb2007.hu suspended or deleted the account instead.
			api.accessRemoved(event.reason === 'account_suspended' ? event.reason : 'access_removed');
		}
		// 'library.progress' (v28) has nothing to do with the job/track queue this store
		// manages -- the /library page reads it directly off its own EventSource.
	}

	const incomingJobs = derived(incoming, ($incoming) =>
		Object.values($incoming).sort(
			(a, b) => new Date(b.created_at).getTime() - new Date(a.created_at).getTime()
		)
	);

	const activeTracks = derived(liveActive, ($liveActive) => Object.values($liveActive));
	/** v54 (U1): only these may warm the page (the layout's ambient field): the viewer's own,
	 * in every view. */
	const ownActiveTracks = derived(activeTracks, ($active) => $active.filter((t) => t.mine));
	/** Whether any download of the viewer's own is receiving: a lane of theirs, or (in
	 * `others`) one the view leaves out. */
	const viewerReceiving = derived(
		[ownActiveTracks, ownReceivingElsewhere],
		([$own, $elsewhere]) => $own.length > 0 || $elsewhere > 0
	);

	return {
		filters,
		page,
		expanded,
		incomingJobs,
		activeTracks,
		ownActiveTracks,
		viewerReceiving,
		refreshOwnElsewhere,
		setFilters,
		reload,
		recountJobs: refreshJobCounts,
		beginResync,
		loadMore,
		setView,
		getView,
		setViewer,
		getResetCount,
		reset,
		toggleExpand,
		isExpanded,
		loadExpandedTracks,
		loadMoreExpandedTracks,
		addJob,
		applyEvent,
		cancelJob,
		cancelTrack,
		retryTrack,
		bumpJob,
		setJobPriority,
		setJobWatch,
		reexpandJob,
		retryFailedTracks,
		archiveJobs,
		unarchiveJobs
	};
}

export const queue = createQueueStore();
