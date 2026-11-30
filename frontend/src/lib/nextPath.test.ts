import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { loginFor, rememberSignInNext, safeNext, takeSignInNext } from './nextPath';

describe('v65 login next', () => {
	it("keeps a share's own path and query", () => {
		const share = '/share?text=Listen%20https%3A%2F%2Fopen.spotify.com%2Ftrack%2Fx&title=a';
		expect(safeNext(share)).toBe(share);
		expect(safeNext('/share')).toBe('/share');
		expect(safeNext('/share#x')).toBe('/share#x');
	});

	it('round-trips through the login address', () => {
		const share = '/share?url=https%3A%2F%2Fopen.spotify.com%2Ftrack%2Fx&text=a+b';
		const login = new URL(loginFor(share), 'https://x.test');
		expect(login.pathname).toBe('/login');
		expect(safeNext(login.searchParams.get('next'))).toBe(share);
	});

	it.each([
		null,
		undefined,
		'',
		'https://evil.example/',
		'http:evil.example',
		'//evil.example/share',
		'///evil.example',
		'/\\evil.example',
		'\\\\evil.example',
		'/\t/evil.example',
		'javascript:alert(1)',
		'share',
		'/login',
		'/login?next=/share',
		// Only /share: nothing else sends anyone to /login with a next.
		'/',
		'/account',
		'/api/tracks/x/file',
		// Dot segments the parser collapses into `//host` (review round 1).
		'/..//evil.example',
		'/.//evil.example',
		'/%2e%2e//evil.example',
		'/x/..//evil.example',
		'/./%2e//evil.example/share?y',
		'/share/..//evil.example'
	])('refuses %s', (raw) => {
		expect(safeNext(raw)).toBeNull();
	});
});

describe('the sign-in next a tab remembers (v73)', () => {
	const store = new Map<string, string>();
	beforeEach(() => {
		store.clear();
		vi.stubGlobal('sessionStorage', {
			getItem: (key: string) => store.get(key) ?? null,
			setItem: (key: string, value: string) => store.set(key, value),
			removeItem: (key: string) => store.delete(key)
		});
	});
	afterEach(() => vi.unstubAllGlobals());

	it('gives back a share once, and nothing after', () => {
		rememberSignInNext('/share?url=x');
		expect(takeSignInNext()).toBe('/share?url=x');
		expect(takeSignInNext()).toBeNull();
	});

	it('forgets an earlier share when a sign-in starts without one', () => {
		rememberSignInNext('/share?url=x');
		rememberSignInNext(null);
		expect(takeSignInNext()).toBeNull();
	});

	it('never gives back a path safeNext refuses', () => {
		store.set('spotdl:sign-in-next', '//evil.example/share');
		expect(takeSignInNext()).toBeNull();
	});

	it('survives storage that refuses', () => {
		vi.stubGlobal('sessionStorage', {
			getItem: () => {
				throw new Error('denied');
			},
			setItem: () => {
				throw new Error('denied');
			},
			removeItem: () => {
				throw new Error('denied');
			}
		});
		expect(() => rememberSignInNext('/share?url=x')).not.toThrow();
		expect(takeSignInNext()).toBeNull();
	});
});
