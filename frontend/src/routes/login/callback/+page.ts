// v73: its own exports, as CLAUDE.md asks of every route, matching the root layout's: a
// prerendered shell (nginx's `location = /login/callback`), the work done in the browser.
export const ssr = false;
export const prerender = true;
