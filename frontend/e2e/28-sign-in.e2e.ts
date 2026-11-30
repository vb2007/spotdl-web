import { expect, test, type Page } from '@playwright/test';
import { m, t } from './support/i18n';
import { mfaIdentity, userIdentity } from './support/stack';
import { signInLink, signInOnVb2007 } from './support/ui';

// Spec 28 (v73; v71's second step before it): "Sign in with vb2007.hu" against the real upstream
// and its real authorize page. The TOTP identity signs in with its authenticator code on
// vb2007.hu itself, a screenshot at every step; then the refusals a browser can meet: Cancel on
// vb2007.hu, a callback with a wrong code, one replayed, one without its state. Desktop only: one
// MFA account takes each 30 s code once, and the upstream counts the failed exchanges.

test.describe.configure({ mode: 'serial' });

test.beforeEach(({ page }) => {
	test.skip(
		test.info().project.name !== 'desktop',
		'single-use codes and the upstream: desktop only'
	);
	// Every test starts with no vb2007.hu session in its browser.
	return page.context().clearCookies({ domain: /(^|\.)vb2007\.hu$/ });
});

async function spotdlSession(page: Page) {
	return (await page.context().cookies()).find((cookie) => cookie.name === 'SPOTDL_SESSION');
}

/** Back on /login, saying `sentence`, signed out, the action focused (the way to try again). */
async function refusedWith(page: Page, sentence: string): Promise<void> {
	await expect(page).toHaveURL(/\/login$/);
	await expect(page.locator('#login-error')).toHaveText(sentence);
	await expect(signInLink(page)).toBeFocused();
	expect(await spotdlSession(page)).toBeUndefined();
}

test('the TOTP identity signs in on vb2007.hu, every step on screen', async ({ page }) => {
	const mfa = mfaIdentity();
	test.skip(!mfa, 'no E2E_MFA_* identity for this slot');
	const shot = (name: string) =>
		page.screenshot({ path: test.info().outputPath(`${name}.png`), fullPage: true });
	// The callback page is on screen only while its post is out: held for its screenshot.
	await page.route('**/api/auth/login/callback', async (route) => {
		await shot('5-callback');
		await route.continue();
	});

	await page.goto('/login');
	await shot('1-login');
	await signInLink(page).click();
	await page.waitForURL(/^https:\/\/vb2007\.hu\/authorize\?/);
	await page.getByLabel('E-mail', { exact: true }).fill(mfa!.email);
	await page.getByLabel('Password', { exact: true }).fill(mfa!.password);
	await shot('2-authorize-password');
	await page.getByRole('button', { name: 'Log in', exact: true }).click();
	const code = page.getByLabel('Code from your authenticator app', { exact: true });
	await expect(code).toBeVisible();
	await shot('3-authorize-totp');
	const { freshTotp } = await import('./support/totp');
	await code.fill(await freshTotp(mfa!.totpSecret!));
	await page.getByRole('button', { name: 'Log in', exact: true }).click();
	await expect(page.getByRole('button', { name: 'Continue', exact: true })).toBeVisible();
	await shot('4-authorize-consent');
	await page.getByRole('button', { name: 'Continue', exact: true }).click();

	await expect(page.getByLabel(t(m.dashboard_submit_input_label), { exact: true })).toBeVisible({
		timeout: 20_000
	});
	await shot('6-dashboard');
	const me = await page.evaluate(() => fetch('/api/auth/me').then((r) => r.json()));
	expect(me.email).toBe(mfa!.email.toLowerCase());
	// The code never stays in the history: the callback's entry was replaced.
	expect(await page.evaluate(() => location.search)).not.toContain('code=');

	// The vb2007.hu session in the same browser is still live (v71's regression: a spotdl
	// sign-in used to log the user out of vb2007.hu).
	const site = await page.context().newPage();
	await site.goto('https://vb2007.hu/');
	const status = await site.evaluate(() =>
		fetch('https://api.vb2007.hu/user', { credentials: 'include' }).then((r) => r.status)
	);
	expect(status).toBe(200);
	await site.close();
});

test('Cancel on vb2007.hu comes back saying so, signed out', async ({ page }) => {
	await page.goto('/login');
	await signInLink(page).click();
	await signInOnVb2007(page, userIdentity(), { approve: false });
	await refusedWith(page, t(m.login_error_denied));
});

test('a wrong code, a replayed callback and one without its state each say so', async ({
	page
}) => {
	// A real started sign-in (its state and this browser's binding cookie), stopped before
	// vb2007.hu: the start is fetched for real, unfollowed, and its redirect answered here (a
	// redirect's own hop can't be routed).
	let authorize = '';
	await page.route('**/api/auth/login/start', async (route) => {
		const response = await route.fetch({ maxRedirects: 0 });
		const { location = '', ...headers } = response.headers();
		authorize = location;
		await route.fulfill({ status: 200, headers, contentType: 'text/plain', body: 'held' });
	});
	await page.goto('/login');
	await signInLink(page).click();
	await expect.poll(() => authorize).not.toBe('');
	const state = new URL(authorize).searchParams.get('state');
	const callback = `/login/callback?code=not-a-real-code&state=${encodeURIComponent(state!)}`;

	// The upstream refuses the code (a real exchange): "vb2007.hu didn't confirm".
	await page.goto(callback);
	await refusedWith(page, t(m.login_error_failed));
	// The same callback again: its state is spent.
	await page.goto(callback);
	await refusedWith(page, t(m.login_error_expired));
	// No state at all.
	await page.goto('/login/callback?code=not-a-real-code');
	await refusedWith(page, t(m.login_error_expired));
});
