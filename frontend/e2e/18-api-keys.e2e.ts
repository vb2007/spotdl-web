import { expect, request, test, type Page } from '@playwright/test';
import type { Job } from '../src/lib/api';
import { m, t, type Lang } from './support/i18n';
import { skipUnlessStrict } from './support/guards';
import { tabTo } from './support/keyboard';
import {
	LEDGER_TRACKS,
	USER_STATE,
	expandWorkerBusy,
	expandWorkerRunning,
	recordHeldSubmission,
	restartExpandWorker,
	stopExpandWorker,
	userIdentity
} from './support/stack';
import { openDashboard, submitUrl } from './support/ui';

// Spec 18 (v53, v75): /account's browser extension keys, keyboard only, in English and Hungarian.
// Since v75 a key is a vb2007.hu API key with this app's scope: the section explains it and links
// to vb2007.hu's key form with the name and the scope filled in (vb2007.hu-vue#359), and the
// local key routes are gone. And the web UI's own cookie submissions, which the extension's
// Spotify allowlist must leave alone: search text still queues, and a link already downloading
// says so instead of queueing it twice.

test.use({ storageState: USER_STATE });

async function keysSection(page: Page, lang: Lang): Promise<void> {
	const tr = <I>(msg: (i: I, o?: { locale?: Lang }) => string, inputs?: I) => t(msg, inputs, lang);
	const me = await page.request.get('/api/auth/me');
	const scope = ((await me.json()) as { api_key_scope: string }).api_key_scope;
	expect(scope).toMatch(/^[a-z0-9-]+:submit$/);
	await page.goto('/account');
	const section = page.getByRole('region', { name: tr(m.account_keys_heading), exact: true });
	await expect(section).toContainText(tr(m.account_keys_hint));
	// No local key form or list any more.
	await expect(section.getByRole('textbox')).toHaveCount(0);
	await expect(section.getByRole('list')).toHaveCount(0);

	const link = section.getByRole('link', { name: tr(m.account_keys_create_upstream), exact: true });
	await tabTo(page, link);
	const href = new URL((await link.getAttribute('href'))!);
	expect(`${href.origin}${href.pathname}`).toBe('https://vb2007.hu/account/api-keys');
	expect(Object.fromEntries(href.searchParams)).toEqual({
		newApiKey: '1',
		name: tr(m.account_keys_link_name),
		scopes: scope
	});
	// Same tab, like the section above it (v72).
	expect(await link.getAttribute('target')).toBeNull();
	const gone = await page.request.get('/api/account/api-keys');
	expect(gone.status()).toBe(404);
}

test("the keys section links to vb2007.hu's key form, keyboard only", async ({ page }) => {
	await keysSection(page, 'en');
});

test('the keys section works in Hungarian, keyboard only', async ({ browser }, testInfo) => {
	test.skip(testInfo.project.name !== 'desktop', 'one Hungarian pass, on desktop');
	const context = await browser.newContext({ storageState: USER_STATE, locale: 'hu-HU' });
	try {
		const page = await context.newPage();
		await keysSection(page, 'hu');
		expect(await page.evaluate(() => document.documentElement.lang)).toBe('hu');
	} finally {
		await context.close();
	}
});

test('the web UI keeps submitting what the allowlist refuses, and says when a link is already queued', async ({
	page,
	baseURL
}, testInfo) => {
	test.setTimeout(180_000);
	// Neither job may expand into a real download: worker-expand is held while they exist
	// (spec 12's pattern), and both are cancelled before it starts again. The URI names a
	// ledger track besides, so even an expansion would settle as a duplicate.
	skipUnlessStrict(!expandWorkerRunning(), 'worker-expand is stopped; not starting it');
	const busy = expandWorkerBusy();
	skipUnlessStrict(busy.length > 0, `worker-expand is busy (${busy.join(', ')}); not stopping it`);
	const spotifyId =
		testInfo.project.name === 'mobile' ? LEDGER_TRACKS.submitMobile : LEDGER_TRACKS.submitDesktop;
	// The form sends any link, a `spotify:` URI included, but never bare words: the allowlist
	// refuses both for the extension, and a cookie request without its header keeps them.
	const uri = `spotify:track:${spotifyId}`;
	const words = `daft punk e2e ${testInfo.project.name} ${Date.now()}`;
	const user = await request.newContext({ baseURL, storageState: USER_STATE });
	const held: string[] = [];
	stopExpandWorker();
	try {
		await openDashboard(page);
		const job = await submitUrl(page, uri);
		held.push(job.id);
		recordHeldSubmission(job.id);
		expect(job.source_url).toBe(uri);
		expect(job.source_type).toBe('search');
		expect((job as Job & { hint: unknown }).hint).toBeNull();
		expect(job.owner_email.toLowerCase()).toBe(userIdentity().email.trim().toLowerCase());

		// Search text, through the same cookie request `api.createJob` makes.
		const search = await page.request.post('/api/jobs', { data: { url: words } });
		expect(search.status()).toBe(201);
		const searchJob = (await search.json()) as Job;
		held.push(searchJob.id);
		recordHeldSubmission(searchJob.id);
		expect(searchJob.source_type).toBe('search');
		expect(searchJob.source_url).toBe(words);

		// The same URI again while its job is still expanding: the same job, 200, and a notice
		// rather than a second row.
		const again = page.waitForResponse(
			(r) => r.request().method() === 'POST' && new URL(r.url()).pathname === '/api/jobs'
		);
		const input = page.getByLabel(t(m.dashboard_submit_input_label), { exact: true });
		await input.fill(uri);
		await input.press('Enter');
		const answer = await again;
		expect(answer.status()).toBe(200);
		const body = (await answer.json()) as Job & { hint: string };
		expect(body.id).toBe(job.id);
		expect(body.hint).toBe('already_queued');
		await expect(page.locator('#submit-error')).toHaveText(t(m.dashboard_submit_already_queued));
		// One row for it in the incoming overlay, not two.
		await expect(
			page
				.getByRole('list', { name: t(m.incoming_heading), exact: true })
				.getByRole('listitem')
				.filter({ hasText: uri })
		).toHaveCount(1);
	} finally {
		try {
			await restartExpandWorker();
		} catch (err) {
			expect.soft(String(err), 'starting worker-expand again').toBe('');
		}
		for (const jobId of held) {
			const job = (await (await user.get(`/api/jobs/${jobId}`)).json()) as Job;
			if (job.status.lifecycle !== 'cancelled') await user.delete(`/api/jobs/${jobId}`);
		}
		if (held.length) await user.post('/api/jobs/archive', { data: { job_ids: held } });
		await user.dispose();
	}
});
