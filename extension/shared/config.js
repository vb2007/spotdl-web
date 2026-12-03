// Settings shared by the background script, the options page and the popup.

export const DEFAULT_ORIGIN = 'https://spotdl.vb2007.hu';

// storage.local only: an API key is a secret, and nothing here is ever synced.
// A key is stored with the origin it was saved for, and goes nowhere else.
export const KEYS = { origin: 'appOrigin', apiKey: 'apiKey', apiKeyOrigin: 'apiKeyOrigin', submissions: 'submissions' };

export const HISTORY_LIMIT = 10;

const LOOPBACK = new Set(['localhost', '127.0.0.1']);

/**
 * The app origin typed into the options page, normalized (`https://host[:port]`), or `null`
 * when it can't be one. Plain HTTP is accepted only on loopback (a dev or agent stack): the
 * session cookie is `Secure`, and an API key must never cross a network in clear text.
 */
export function normalizeOrigin(input) {
	if (typeof input !== 'string') return null;
	let text = input.trim();
	if (text === '') return null;
	// No scheme: https, except on this computer (a dev or agent stack runs plain http).
	if (!/^[a-z][a-z0-9+.-]*:\/\//i.test(text)) {
		text = /^(localhost|127\.0\.0\.1)(:\d+)?(\/|$)/i.test(text) ? `http://${text}` : `https://${text}`;
	}
	let url;
	try {
		url = new URL(text);
	} catch {
		return null;
	}
	if (url.username || url.password) return null;
	if (url.protocol === 'https:') return url.origin;
	if (url.protocol === 'http:' && LOOPBACK.has(url.hostname)) return url.origin;
	return null;
}

/**
 * The host permission an origin needs. A Firefox match pattern has no port (docs/GOTCHAS.md
 * v53: `http://127.0.0.1:5176/*` is invalid, not merely ungranted), so a port-bearing origin
 * asks for its host on every port.
 */
export function originPattern(origin) {
	const url = new URL(origin);
	return `${url.protocol}//${url.hostname}/*`;
}

/** v75: a vb2007.hu API key's shape (`vbk_` and 43 characters); the app is the judge of the rest. */
export const API_KEY_RE = /^vbk_[A-Za-z0-9_-]{43}$/;

export function looksLikeApiKey(value) {
	return typeof value === 'string' && API_KEY_RE.test(value.trim());
}

/**
 * v75: where to create a key. For the default app, vb2007.hu's key form with spotdl's app scope
 * (`spotdl:submit`, the production client's) ticked and `name` filled in. Another address's
 * client, and so its scope, isn't known here: its own account page, whose button carries it.
 */
export function keyLink(origin, name) {
	if (origin !== DEFAULT_ORIGIN) return `${origin}/account`;
	const query = new URLSearchParams({ newApiKey: '1', name, scopes: 'spotdl:submit' });
	return `https://vb2007.hu/account/api-keys?${query}`;
}

/**
 * The saved settings. `origin` overrides the saved address (the options page checking one
 * before saving it). The key comes back only for the origin it was saved for, so it's never
 * sent to an address typed later.
 */
export async function readSettings(storage, origin = null) {
	const stored = await storage.local.get([KEYS.origin, KEYS.apiKey, KEYS.apiKeyOrigin]);
	const target = origin ?? normalizeOrigin(stored[KEYS.origin] ?? '') ?? DEFAULT_ORIGIN;
	const key = typeof stored[KEYS.apiKey] === 'string' && stored[KEYS.apiKey] !== '' ? stored[KEYS.apiKey] : null;
	const keyOrigin = normalizeOrigin(stored[KEYS.apiKeyOrigin] ?? '') ?? DEFAULT_ORIGIN;
	// v75: an old spotdl key (`sdw_`, before 1.1.0) no longer works anywhere: never sent.
	const usable = key && keyOrigin === target && looksLikeApiKey(key) ? key.trim() : null;
	return { origin: target, apiKey: usable, storedKey: key, keyOrigin, oldKey: Boolean(key) && !looksLikeApiKey(key) };
}
