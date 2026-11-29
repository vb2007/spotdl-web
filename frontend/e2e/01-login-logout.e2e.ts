import { expect, request, test } from '@playwright/test';
import {
	ADMIN_STATE,
	adminIdentity,
	missingTrackUrl,
	readSeed,
	userIdentity
} from './support/stack';
import { m, t } from './support/i18n';
import { jobToggle, loginViaUi, logoutViaUi, submitUrl } from './support/ui';

/** v73: watches every document of this origin for what the next identity must never see, from
 * the moment it's armed: text (`needles`) and, with `othersLabel`, the admin's other-users view
 * (its URL, an owner tag, its control). Since v73 a sign-in is a new document (out to vb2007.hu
 * and back), so the watch is an init script, and what it saw is kept in sessionStorage. */
function watchForLeaks(): void {
	const read = (key: string) => JSON.parse(sessionStorage.getItem(key) ?? 'null');
	const watch = read('e2eWatch') as { needles: string[]; othersLabel?: string } | null;
	if (!watch) return;
	const check = () => {
		const leaks = (read('e2eLeaks') ?? []) as string[];
		const text = document.body?.textContent ?? '';
		for (const needle of watch.needles) if (text.includes(needle)) leaks.push(needle);
		if (watch.othersLabel) {
			if (location.search.includes('view=')) leaks.push(`url ${location.search}`);
			if (document.querySelector('.owner')) leaks.push('an owner tag');
			const buttons = [...document.querySelectorAll('button')];
			if (buttons.some((b) => b.textContent?.trim() === watch.othersLabel))
				leaks.push('the view control');
		}
		sessionStorage.setItem('e2eLeaks', JSON.stringify(leaks));
	};
	check();
	new MutationObserver(check).observe(document, {
		childList: true,
		subtree: true,
		characterData: true
	});
}

/** Arms the watch (on this document and every later one) and clears what it saw. */
async function armLeakWatch(
	page: import('@playwright/test').Page,
	watch: { needles: string[]; othersLabel?: string }
): Promise<void> {
	await page.evaluate((armed) => {
		sessionStorage.setItem('e2eWatch', JSON.stringify(armed));
		sessionStorage.setItem('e2eLeaks', '[]');
	}, watch);
	await page.evaluate(watchForLeaks);
}

async function leaksSeen(page: import('@playwright/test').Page): Promise<string[] | null> {
	return page.evaluate(() => JSON.parse(sessionStorage.getItem('e2eLeaks') ?? 'null'));
}

// Spec 1. Fresh context: both identities go through the real "Sign in with vb2007.hu", in the
// same tab.
test('login, logout, and no first-identity row flashes for the next identity', async ({
	page,
	baseURL
}) => {
	await page.addInitScript(watchForLeaks);
	const seed = readSeed();
	const failedUrl = missingTrackUrl();
	let failedJobId: string | undefined;

	try {
		await loginViaUi(page, adminIdentity());
		await expect(jobToggle(page, seed.admin.title)).toBeVisible();

		// The incoming overlay renders without a loading gate (v22), which is exactly where a
		// store that survives logout shows the previous identity's rows. Give it one.
		failedJobId = (await submitUrl(page, failedUrl)).id;
		const incoming = page.getByRole('list', { name: 'Incoming submissions' });
		await expect(incoming.getByText(failedUrl)).toBeVisible();
		await expect(incoming.getByText(/couldn’t read this/)).toBeVisible({
			timeout: 60_000
		});

		await logoutViaUi(page);

		// The watch sees every render of every document from here: this /login, and (v73) the ones
		// the sign-in brings back from vb2007.hu, however brief.
		await armLeakWatch(page, { needles: [failedUrl, seed.admin.title] });

		await loginViaUi(page, userIdentity());
		await expect(jobToggle(page, seed.user.title)).toBeVisible();
		// Leave the stream's resync time to land, so a late render would be seen too.
		await page.waitForTimeout(2000);

		expect(await leaksSeen(page)).toEqual([]);

		await logoutViaUi(page);
		await expect(page).toHaveURL(/\/login$/);

		// v54: the same from the admin's "other users" view. Its rows are someone else's (they
		// carry an owner tag) and its scope lives in the store and the URL; none of it may reach
		// the next identity's dashboard, however briefly.
		await loginViaUi(page, adminIdentity());
		const viewing = page.getByRole('group', { name: t(m.queuectl_viewing_label), exact: true });
		await viewing.getByRole('button', { name: t(m.queuectl_viewing_others), exact: true }).click();
		await expect(page).toHaveURL(/\?view=others$/);
		await expect(jobToggle(page, seed.user.title)).toBeVisible();
		await expect(jobToggle(page, seed.admin.title)).toHaveCount(0);
		await expect(page.locator('.owner').first()).toBeVisible();

		await logoutViaUi(page);
		await armLeakWatch(page, { needles: [], othersLabel: t(m.queuectl_viewing_others) });
		const scoped: string[] = [];
		const onRequest = (r: { url: () => string }) => {
			if (/[?&](view|all_users)=/.test(r.url())) scoped.push(r.url());
		};
		page.on('request', onRequest);

		await loginViaUi(page, userIdentity());
		await expect(jobToggle(page, seed.user.title)).toBeVisible();
		await page.waitForTimeout(2000);
		page.off('request', onRequest);
		expect(await leaksSeen(page)).toEqual([]);
		expect(scoped, "the next identity's page asks for no admin view").toEqual([]);

		await logoutViaUi(page);
		await expect(page).toHaveURL(/\/login$/);
	} finally {
		if (failedJobId) {
			const admin = await request.newContext({ baseURL, storageState: ADMIN_STATE });
			const cancelled = await admin.delete(`/api/jobs/${failedJobId}`);
			expect.soft(cancelled.status(), 'dismissing the failed job').toBe(200);
			await admin.dispose();
		}
	}
});
