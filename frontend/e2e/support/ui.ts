import { writeFileSync } from 'node:fs';
import { expect, type Browser, type Locator, type Page, type Response } from '@playwright/test';
import type { Job } from '../../src/lib/api';
import { m, t, type Lang } from './i18n';
import type { Identity } from './stack';
import { freshTotp } from './totp';

/** v73: /login's one action, "sign in with vb2007.hu" (in the page's language). */
export function signInLink(page: Page, lang?: Lang): Locator {
	return page.getByRole('link', { name: t(m.login_signin, {}, lang), exact: true });
}

/** v73: the vb2007.hu half of a sign-in, from its authorize page to the consent's answer: its
 * login form, the authenticator code for an MFA identity (v71's TOTP helper), then Continue (or
 * Cancel, `approve: false`). vb2007.hu's pages are its own, in English in every project. */
export async function signInOnVb2007(
	page: Page,
	identity: Identity,
	{ approve = true }: { approve?: boolean } = {}
): Promise<void> {
	await page.waitForURL(/^https:\/\/vb2007\.hu\/authorize\?/);
	await page.getByLabel('E-mail', { exact: true }).fill(identity.email);
	await page.getByLabel('Password', { exact: true }).fill(identity.password);
	await page.getByRole('button', { name: 'Log in', exact: true }).click();
	if (identity.totpSecret) {
		const code = page.getByLabel('Code from your authenticator app', { exact: true });
		await code.fill(await freshTotp(identity.totpSecret));
		await page.getByRole('button', { name: 'Log in', exact: true }).click();
	}
	await page.getByRole('button', { name: approve ? 'Continue' : 'Cancel', exact: true }).click();
}

/** Signs in through the real "Sign in with vb2007.hu" (the real upstream) and waits for the
 * dashboard. The context's vb2007.hu session is dropped first, so every sign-in starts at its
 * login form whoever signed in before. */
export async function loginViaUi(page: Page, identity: Identity, lang?: Lang): Promise<void> {
	await page.context().clearCookies({ domain: /(^|\.)vb2007\.hu$/ });
	if (new URL(page.url()).pathname !== '/login') await page.goto('/login');
	await signInLink(page, lang).click();
	await signInOnVb2007(page, identity);
	await expect(
		page.getByLabel(t(m.dashboard_submit_input_label, {}, lang), { exact: true })
	).toBeVisible({
		timeout: 20_000
	});
}

/** v73: signs in through the real "Sign in with vb2007.hu" (the real authorize page, so the real
 * upstream) in a fresh browser context of its own, so no other identity's vb2007.hu session is
 * there to reuse, and saves its SPOTDL_SESSION to `statePath` for the specs to reuse. Nothing else
 * is kept: not the sign-in's vb2007.hu session, which the specs never need. */
export async function signInAndSave(
	browser: Browser,
	baseURL: string,
	identity: Identity,
	statePath: string
): Promise<void> {
	const context = await browser.newContext({ baseURL, locale: 'en-US' });
	try {
		// Outside a test (global setup): no project to take the language from; this context's is en.
		await loginViaUi(await context.newPage(), identity, 'en');
		const { cookies } = await context.storageState();
		const host = new URL(baseURL).hostname;
		// v52 (D6): the suite runs on http://127.0.0.1, where Playwright's request contexts (unlike
		// Chromium) never send a `Secure` cookie: they count only `localhost` as a secure origin
		// over plain HTTP. The saved session drops the flag, so every context made from it sends
		// it. The server still sets it, and a sign-in the browser makes itself keeps it.
		const session = cookies
			.filter((cookie) => cookie.name === 'SPOTDL_SESSION' && cookie.domain === host)
			.map((cookie) => ({ ...cookie, secure: false }));
		if (session.length !== 1) throw new Error('the sign-in left no session');
		writeFileSync(statePath, JSON.stringify({ cookies: session, origins: [] }));
	} catch (err) {
		throw new Error(`signing in as ${identity.email} failed: ${String(err)}`, { cause: err });
	} finally {
		await context.close();
	}
}

export async function logoutViaUi(page: Page): Promise<void> {
	await page.getByRole('button', { name: t(m.dashboard_disconnect), exact: true }).click();
	await expect(signInLink(page)).toBeVisible();
}

/** Loads the dashboard and waits until the stream's first resync has landed. Every resync
 * re-renders the job list (its "Loading…" swap unmounts the rows), so anything expanded before
 * it would collapse again. "Loading…" alone isn't a safe signal: the page's 5s fallback reload
 * can clear it before a slow stream opens and re-lists. */
export async function openDashboard(page: Page): Promise<void> {
	let streamOpened = false;
	let resynced = false;
	const onResponse = (r: Response) => {
		if (r.request().method() !== 'GET') return;
		const path = new URL(r.url()).pathname;
		if (path === '/api/stream') streamOpened = true;
		else if (streamOpened && path === '/api/jobs') resynced = true;
	};
	page.on('response', onResponse);
	try {
		await page.goto('/');
		await expect(page.getByLabel(t(m.dashboard_submit_input_label), { exact: true })).toBeVisible();
		await expect.poll(() => resynced, { message: "the stream's first resync" }).toBe(true);
		await expect(page.getByText(t(m.dashboard_count_loading))).toHaveCount(0);
	} finally {
		page.off('response', onResponse);
	}
}

/** The whole job row (`<li>`), named by its title (v41: `aria-labelledby` on the row), so its
 * actions and progress can be read in scope. */
export function jobRow(page: Page, title: string): Locator {
	return page
		.getByRole('list', { name: t(m.dashboard_list_jobs), exact: true })
		.getByRole('listitem', { name: title, exact: true });
}

/** The expand/collapse toggle of a job row: since v41 its name is what it shows (status,
 * title, type), so it's the row's first button carrying the title. */
export function jobToggle(page: Page, title: string): Locator {
	return jobRow(page, title)
		.getByRole('button', { name: literal(title) })
		.first();
}

/** A track row's expand button inside an expanded job, by the track title in its name. */
export function trackToggle(page: Page, jobTitle: string, trackTitle: string): Locator {
	return jobRow(page, jobTitle)
		.getByRole('list', { name: t(m.job_tracks_label), exact: true })
		.getByRole('button', { name: literal(trackTitle) });
}

/** Submits a URL through the dashboard form and returns the job the API created. */
export async function submitUrl(page: Page, url: string): Promise<Job> {
	const created = page.waitForResponse(
		(r) => r.request().method() === 'POST' && new URL(r.url()).pathname === '/api/jobs'
	);
	await page.getByLabel(t(m.dashboard_submit_input_label), { exact: true }).fill(url);
	await page.getByRole('button', { name: t(m.dashboard_submit), exact: true }).click();
	const response = await created;
	expect(response.status()).toBe(201);
	return (await response.json()) as Job;
}

/** Matches `text` literally anywhere in an accessible name. */
export function literal(text: string): RegExp {
	return new RegExp(escape(text));
}

function escape(text: string): string {
	return text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}
