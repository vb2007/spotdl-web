// v65: where `/login?next=…` goes once signed in. A share opened signed out comes back to its
// own `/share?…` after the login, and nothing else: `/share` is the one page that sends anyone
// here with a `next`, so it's the one path accepted (with its query). Never a link off the site
// (`//host`, `/\host`, `https://…`, `javascript:`, or dot segments that normalize to `//host`).

// Any fixed origin: a path that resolves onto another one isn't a path of this site.
const BASE = 'https://app.invalid';

/** `raw` as a same-origin path (path, query, fragment), or null if it's anything else. */
export function safeNext(raw: string | null | undefined): string | null {
	if (!raw || !raw.startsWith('/') || raw.startsWith('//') || raw.includes('\\')) return null;
	// eslint-disable-next-line no-control-regex -- control characters are exactly what's refused
	if (/[\u0000-\u001f\u007f]/.test(raw)) return null;
	let parsed: URL;
	try {
		parsed = new URL(raw, BASE);
	} catch {
		return null;
	}
	if (parsed.origin !== BASE || parsed.pathname !== '/share') return null;
	const path = parsed.pathname + parsed.search + parsed.hash;
	// What's returned is checked too, not only what came in: the parser collapses `/..//host`
	// into `//host`, a protocol-relative link off the site (review round 1).
	if (path.startsWith('//') || path.includes('\\') || new URL(path, BASE).origin !== BASE)
		return null;
	return path;
}

// v73: where a sign-in started in this tab was for, kept until its callback: a refusal the server
// can't tie to the sign-in (expired, or Redis or the api down) has no `next` of its own.
const SIGN_IN_NEXT = 'spotdl:sign-in-next';

/** v73: remembers `next` for this tab's sign-in under way (nothing to remember clears it). */
export function rememberSignInNext(next: string | null): void {
	try {
		if (next) sessionStorage.setItem(SIGN_IN_NEXT, next);
		else sessionStorage.removeItem(SIGN_IN_NEXT);
	} catch {
		// Storage refused (a private window): the server's own `next` still covers most refusals.
	}
}

/** v73: the `next` this tab's sign-in started with, read once, through `safeNext`. */
export function takeSignInNext(): string | null {
	try {
		const next = sessionStorage.getItem(SIGN_IN_NEXT);
		sessionStorage.removeItem(SIGN_IN_NEXT);
		return safeNext(next);
	} catch {
		return null;
	}
}

/** The `/login` address that comes back to `path` (with its query) after signing in. */
export function loginFor(path: string): string {
	return `/login?next=${encodeURIComponent(path)}`;
}
