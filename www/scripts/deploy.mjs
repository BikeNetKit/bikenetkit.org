#!/usr/bin/env node
// Build the static site and rsync it to the server's website dir.
//
//   pnpm deploy:site                  # vite build, then rsync build/ -> server website dir
//   pnpm deploy:site -- --skip-build  # rsync the existing build/ without rebuilding
//   pnpm deploy:site -- --dry-run     # show what rsync would transfer, change nothing
//   pnpm deploy:placeholder           # build with the "coming soon" placeholder on,
//                                     # rsync to the placeholder website dir (--placeholder)
//   pnpm deploy:preview               # full build, rsync to the dir the preview vhost
//                                     # serves (--preview)
//
// adapter-static outputs to build/ (no base path). --delete prunes stale files server-side.
// The GeoJSON and screenshots are served off-repo from data.bikenetkit.org (see www/DEPLOY_DATA.md),
// not from the site origin, and no longer live under static/ — so the build carries neither. Both
// flags below are baked in at build time, so --placeholder must rebuild.
//   - PUBLIC_LANDING_PLACEHOLDER shows the "coming soon" page instead of the full landing.
//   - PLACEHOLDER_ONLY (see svelte.config.js) additionally narrows prerendering to `/`, `/design`
//     and the `/DESIGN.md` file it links to, since the placeholder links to none of the map routes — without it the build
//     would prerender every city's GeoJSON into __data.json (~6 GB) for a page that never serves
//     it. `/design` is the hidden design-system reference page; it is unlisted but carries its
//     own `noindex`.
//   - PUBLIC_DATA_URL is always forced to the data subdomain (www/.env leaves it empty for local
//     dev, which would 404 once data/ is excluded from the rsync below).
//   - A placeholder deploy also rewrites 404.html into a redirect to `/` (step 3 below), so the
//     deep links the docs site publishes land on the placeholder rather than a branded error page.
//     `/design` needs no exemption from that redirect: the stub only ever fires for URLs the build
//     did not emit, and `/design` is emitted.
import { existsSync, readFileSync, writeFileSync } from 'node:fs';
import { execFileSync } from 'node:child_process';
import path from 'node:path';
import {
	WWW_ROOT,
	getDeployConfig,
	requireGnuRsync,
	run,
	withTrailingSlash
} from './server-config.mjs';
import { CONTACT_EMAIL, REPORT_EMAIL } from '../src/lib/site.js';

const args = process.argv.slice(2);
const skipBuild = args.includes('--skip-build');
const dryRun = args.includes('--dry-run');
const placeholder = args.includes('--placeholder');
const preview = args.includes('--preview');
if (placeholder && preview) {
	console.error('[deploy] --placeholder and --preview name different targets; pick one.');
	process.exit(1);
}

// Before anything slow: the upload at the end needs an rsync that honours --chmod.
requireGnuRsync('deploy');

// `main` is meant to record what is live, and it changes only through merged pull requests.
// Nothing here enforces that — this rsyncs whatever is checked out — so deploying anything other
// than the pushed `main` is allowed but leaves `main` describing a site that is not the one being
// served. Warn rather than block: hotfixes, rollbacks and placeholder deploys are legitimate
// reasons to publish from elsewhere, and a hard stop would just get worked around. The warning
// prints on a dry run too, so it can be seen without publishing.
// A preview deploy is exempt: it publishes nothing, and staging a pull request's branch there is
// the normal case.
if (!placeholder && !preview) {
	const git = (args, options = {}) =>
		execFileSync('git', args, {
			encoding: 'utf8',
			cwd: WWW_ROOT,
			stdio: 'pipe',
			...options
		}).trim();
	let branch = '';
	try {
		branch = git(['rev-parse', '--abbrev-ref', 'HEAD']);
	} catch {
		// Not a git checkout, or git is unavailable. Nothing to check against.
	}
	if (branch && branch !== 'main') {
		console.warn(`\n[deploy] Publishing from '${branch}', not 'main'.`);
		console.warn('[deploy] main is supposed to record what is live, so it will now be wrong.');
		console.warn('[deploy] Merge the pull request first, then deploy from main:');
		console.warn('[deploy]   git switch main && git pull --ff-only\n');
	} else if (branch === 'main') {
		// On main, but is it the main everyone else sees? A pull request merged on GitHub and not
		// pulled yet, or a local commit that never went through one, both publish something
		// origin/main does not describe.
		let head = '';
		let remote = '';
		try {
			try {
				git(['fetch', '--quiet', 'origin', 'main'], { timeout: 15000 });
			} catch {
				// Offline or no such remote: compare against the last origin/main this checkout saw.
			}
			head = git(['rev-parse', 'HEAD']);
			remote = git(['rev-parse', '--verify', '--quiet', 'refs/remotes/origin/main']);
		} catch {
			// No origin/main to compare with.
		}
		if (head && remote && head !== remote) {
			console.warn('\n[deploy] Local main is not the main on origin.');
			console.warn(`[deploy]   local  ${head.slice(0, 8)}`);
			console.warn(`[deploy]   origin ${remote.slice(0, 8)}`);
			console.warn('[deploy] Publishing this leaves origin/main describing a different site.');
			console.warn('[deploy] Bring it in line first: git pull --ff-only\n');
		}
	}
}

// The three targets are different directories, and the apex vhost serves exactly one of them:
//
//   deploy:site         -> DEPLOY_WEB_PATH             ~/bikenetkit/website/          bikenetkit.org
//   deploy:preview      -> DEPLOY_PREVIEW_WEB_PATH     ~/bikenetkit/preview-website/  the preview vhost (noindex)
//   deploy:placeholder  -> DEPLOY_PLACEHOLDER_WEB_PATH ~/bikenetkit/placeholder-website/
//
// The preview is where a build is looked at before it is live. To promote what was checked there,
// run `deploy:site -- --skip-build` straight after: it ships the same build/ rather than a rebuild
// of it. placeholder-website/ is the "coming soon" root the apex served before launch; nothing
// serves it now, and it is kept as a rollback target.
//
// Which directory the apex serves is an nginx `root` line (DEPLOY_NGINX.md §2), not a flag here.
// Keep it that way: a flag in this script would imply the switch lives in the repo, and someone
// would eventually believe it.

// The full site publishes /legal — a privacy notice, a controller address and an accessibility
// contact — plus a "report a problem" link on every page. Shipping any of those addresses while
// its constant is still the deliberately-broken placeholder would publish a notice nobody can
// write to, which is worse than having none. Deliberately a deploy-time gate, not a build-time
// one: local builds must keep working while an address is still outstanding.
const unsetAddresses = Object.entries({ CONTACT_EMAIL, REPORT_EMAIL })
	.filter(([, value]) => value.includes('REPLACE-ME'))
	.map(([name]) => name);
if (!placeholder && unsetAddresses.length > 0) {
	console.error(
		`[deploy] still the placeholder in src/lib/site.js: ${unsetAddresses.join(', ')}.\n` +
			'         /legal (privacy notice, accessibility feedback) and every "report a problem"\n' +
			'         link would ship with an unreachable address. Set the real address first, or\n' +
			'         deploy the placeholder site with `pnpm deploy:placeholder`.'
	);
	process.exit(1);
}

const { host, webPath, placeholderWebPath, previewWebPath, publicDataUrl } = getDeployConfig();
const targetPath = placeholder ? placeholderWebPath : preview ? previewWebPath : webPath;

// 1. Build (unless skipped). process.env wins over www/.env in Vite, so these override the local
// defaults for this build only.
if (!skipBuild) {
	// REQUIRE_DISPLAY_FONT turns check-fonts.mjs from a warning into a hard failure. A build missing
	// Bespoke Sans still succeeds and still looks plausible — headings just fall back to a generic
	// sans — so nothing about the output would tell you before visitors did.
	const buildEnv = { ...process.env, PUBLIC_DATA_URL: publicDataUrl, REQUIRE_DISPLAY_FONT: '1' };
	if (placeholder) {
		buildEnv.PUBLIC_LANDING_PLACEHOLDER = 'true';
		buildEnv.PLACEHOLDER_ONLY = 'true';
	}
	await run('pnpm', ['build'], { env: buildEnv });
}

// 2. Verify the build exists before syncing.
const buildDir = path.join(WWW_ROOT, 'build');
if (!existsSync(path.join(buildDir, 'index.html'))) {
	console.error(
		`[deploy] No build found at ${path.relative(WWW_ROOT, buildDir)}/index.html.\n` +
			`         Run \`pnpm deploy\` (without --skip-build) or \`pnpm build\` first.`
	);
	process.exit(1);
}

// 3. Placeholder only: PLACEHOLDER_ONLY narrows prerendering to `/`, `/design` and `/DESIGN.md`,
// so every other URL — including the deep map links the docs site publishes — falls through to
// 404.html. On a placeholder deploy that should land the reader on the placeholder, not on a
// branded error page offering links that 404 too.
// A body-level redirect rather than an nginx `error_page … return 302`: this way the artifact
// carries its own behavior instead of depending on a vhost line. The HTTP status stays 404 on
// purpose — a placeholder publishes none of these URLs, and a crawler should be told so.
//
// Until 2026-09-30 the apex resolved to OVH shared hosting, which served a hand-uploaded copy of
// this build through Apache, so this step also wrote a `.htaccess` for it. The apex now points at
// the nginx server, so that file is gone.
const placeholderRedirect = '<meta http-equiv="refresh" content="0; url=/">';
const notFoundPage = path.join(buildDir, '404.html');
if (placeholder) {
	writeFileSync(
		notFoundPage,
		`<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="robots" content="noindex">
<title>BikeNetKit</title>
${placeholderRedirect}
<script>location.replace('/');</script>
</head>
<body><p>Redirecting to <a href="/">bikenetkit.org</a>…</p></body>
</html>
`
	);
	console.log(
		'[deploy] placeholder: /, /design and /DESIGN.md prerendered, 404.html redirects to /'
	);
} else if (
	skipBuild &&
	existsSync(notFoundPage) &&
	readFileSync(notFoundPage, 'utf8').includes(placeholderRedirect)
) {
	// The stub above is written into build/, so a `deploy:site --skip-build` straight after a
	// placeholder deploy would publish it as the real site's 404 — every unmatched URL silently
	// bouncing to the landing instead of showing the branded page. Rebuild rather than guess.
	console.error(
		'[deploy] build/ is left over from a placeholder deploy (its 404.html redirects to /).\n' +
			'         It holds only the placeholder page set — shipping it as the real site would\n' +
			'         replace the branded 404 with a bounce to the landing. Re-run without --skip-build.'
	);
	process.exit(1);
}

// 4. The display font has to be in what ships, not just in static/. The build step above already
// fails without it, but --skip-build uploads whatever build/ holds, and a plain `pnpm build` only
// warns. So check the artifact itself, on every path to the server.
await run('node', [path.join(WWW_ROOT, 'scripts/check-fonts.mjs'), '--build']);

// 5. rsync the build to the server. Exclude macOS / VCS cruft that adapter-static may leave.
// No data/ or screenshots/ exclusions any more: those trees moved out of static/ (to www/data/ and
// www/screenshots/, see vite.config.js), so the build never contains them in the first place rather
// than copying ~2.4 GB in only for this rsync to drop it again.
// --chmod normalises modes on the way up: nginx runs as a different user than the one rsync writes
// as, so a file that is 0600 locally arrives unreadable and serves as a 403. Git does not record
// read bits, so a freshly dropped-in asset (the 2026-11-02 press kit) can carry that mode without
// anything in the repo showing it. -a would otherwise faithfully copy it. macOS's own rsync cannot
// do this, which is what `requireGnuRsync` at the top is for.
const rsyncArgs = [
	'-az',
	'--delete',
	'--progress',
	'--chmod=D755,F644',
	'--exclude=.DS_Store',
	'--exclude=.git',
	'-e',
	'ssh'
];
if (dryRun) rsyncArgs.push('--dry-run');
rsyncArgs.push(withTrailingSlash(buildDir), `${host}:${withTrailingSlash(targetPath)}`);
await run('rsync', rsyncArgs);

console.log(`\n[deploy] done${placeholder ? ' (placeholder)' : preview ? ' (preview)' : ''}.`);
