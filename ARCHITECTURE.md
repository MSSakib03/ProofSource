<div align="center">

<img src="static/favicon.svg" alt="ProofSource logo" width="80" height="80" />

# ProofSource — Architecture

**System design, data model and internals**

![Python](https://img.shields.io/badge/Python-3.11-294584)
![Flask](https://img.shields.io/badge/Flask-3.0-236798)
![SQLAlchemy](https://img.shields.io/badge/SQLAlchemy-2.x-006699)
![Vue](https://img.shields.io/badge/Vue-3-4D8AC0)
![Tests](https://img.shields.io/badge/tests-440%2B%20passing-2e7d32)

</div>

ProofSource is a web tool for running **proofreading contests on Wikisource** (any language). It tracks which pages were proofread during a contest, lets reviewers (juries) accept or reject them, keeps a leaderboard, and supports multi-wiki **central contests** with one combined leaderboard.

- **Live:** `https://proofsource.toolforge.org` · **Staging:** `https://proofsource-test.toolforge.org`
- **Hosting:** Wikimedia Toolforge (Kubernetes webservice, `python3.11`, uWSGI)
- **Stack:** Python 3.11 · Flask 3.0 · Flask-SQLAlchemy 3.1 (SQLAlchemy 2.x) · **ToolsDB (MariaDB)** in production, SQLite for local development · Vue 3 (self-hosted, single HTML template) · Tailwind CSS built at development time (original Wikisource-blue theme, Codex-style components; no CDN)
- **Login:** MediaWiki **OAuth 2.0** (meta.wikimedia.org)
- **UI languages:** 26 (in the menu English first, then Bangla, then alphabetical; a first visit opens in the browser's language when the tool has it, else in English), through one central translation table; four of them (Arabic, Hebrew, Persian, Urdu) are right-to-left

> 📖 For end users, see [README.md](README.md).

## Table of contents

1. [Repository / file layout](#1-repository--file-layout)
2. [Configuration](#2-configuration-environment-variables)
3. [Authentication](#3-authentication-oauth-20)
4. [Data model](#4-data-model-modelspy)
5. [Core logic](#5-core-logic)
6. [HTTP routes](#6-http-routes-summary)
7. [Frontend](#7-frontend-templatesindexhtml)
8. [Testing](#8-testing)
9. [Deployment](#9-deployment)

## System overview

```mermaid
flowchart LR
    U[Browser<br/>Vue 3 SPA] -- JSON API --> F[Flask app<br/>app.py]
    F --> DB[(ToolsDB MariaDB<br/>SQLite in dev<br/>models.py)]
    F --> W[wiki_engine.py]
    W -- MediaWiki API --> WS[(Wikisource wikis)]
    F --> B[backup_engine.py]
    B --> BK[(~/proofsource_backups)]
    U -- OAuth 2.0 --> M[meta.wikimedia.org]
    M -- callback --> F
```

```mermaid
flowchart TD
    H[Central contest<br/>rules: dates, points, policies] --> C1[Project contest bn]
    H --> C2[Project contest hi]
    H --> C3[Project contest as]
    C1 --> B1[Index books] --> P1[Contest pages]
    P1 --> R[Review / leaderboard]
```

---

## 1. Repository / file layout

This repository maps directly to `~/www/python/src` on Toolforge:

```
~/www/python/
├── uwsgi.ini                 # Copy from deploy/uwsgi.ini (buffer-size = 65535 for OAuth 2.0 callbacks)
├── venv/                     # Python virtualenv (created once inside `webservice python3.11 shell`)
└── src/                      # Git repository root
    ├── app.py                # Flask app: routes, permissions, sync, statistics, central contests
    ├── models.py             # SQLAlchemy models + backward-compatible migration
    ├── wiki_engine.py        # All Wikisource/MediaWiki API access + proofread eligibility rules
    ├── backup_engine.py      # JSON/CSV export, signed backups, validated restore, DB snapshots
    ├── security.py           # CSRF, security headers/CSP, token encryption, rate limiting, URL checks
    ├── db_config.py          # Database URL resolution (DATABASE_URL / ToolsDB / SQLite) + pool options
    ├── manage.py             # CLI: check-db, copy-db (SQLite -> ToolsDB), snapshot, sync, rescan, check-i18n
    ├── requirements.txt      # Python dependencies
    ├── deploy/
    │   └── uwsgi.ini         # Toolforge uWSGI config (copied to ~/www/python/uwsgi.ini)
    ├── templates/index.html  # Whole frontend: Vue 3 app (served in two parts, see "Page delivery")
    ├── translations/         # one <code>.json per language (26); en.json is the reference: every UI string
    ├── i18n_tools.py         # Language list (_LANGS), loads translations and checks them (python3 manage.py check-i18n)
    ├── static/css/app.css    # Built stylesheet (committed; rebuild with `npm run build:css`)
    ├── static/src/app.css    # Stylesheet source: Codex tokens + components
    ├── static/vendor/        # Self-hosted Vue 3 and DOMPurify (see static/vendor/README.md)
    ├── static/favicon.svg    # Favicon (adapts to light/dark browser theme)
    ├── tailwind.config.js, package.json   # CSS build tooling (development only)
    ├── tests/                # Automated tests (network mocked), incl. test_security.py
    └── instance/proofsource_v5.db   # SQLite database for local development (gitignored)
~/proofsource_backups/        # Snapshots and JSON backups (outside the app folder on purpose)
```

---

## 2. Configuration (environment variables)

Set with `toolforge envvars create NAME VALUE`. Secrets are never stored in code.

| Variable | Purpose | Default |
|---|---|---|
| `OAUTH2_CLIENT_ID` | OAuth 2.0 client key (meta.wikimedia.org consumer) | — required |
| `OAUTH2_CLIENT_SECRET` | OAuth 2.0 client secret | — required |
| `OAUTH2_REDIRECT_URI` | Must equal the consumer's registered callback | `https://proofsource.toolforge.org/auth/callback` |
| `OAUTH2_BASE` | OAuth endpoint base | `https://meta.wikimedia.org/w/rest.php/oauth2` |
| `OAUTH2_USE_PKCE` | `0` turns PKCE off (only if the consumer ever rejects it) | `1` |
| `SECRET_KEY` | Flask session signing key; also derives the OAuth-token encryption key and the backup signing key | auto-generated and stored in `~/.proofsource_secret_key` (mode 0600) |
| `TOOLSDB_DATABASE` | **Production:** ToolsDB database, e.g. `proofsource` → `<user>__proofsource`. Credentials come from `TOOL_TOOLSDB_USER`/`TOOL_TOOLSDB_PASSWORD` (Toolforge envvars) or `~/replica.my.cnf` | — |
| `TOOLSDB_HOST` | ToolsDB host | `tools.db.svc.wikimedia.cloud` |
| `DATABASE_URL` | Any SQLAlchemy URL; overrides `TOOLSDB_DATABASE` | `sqlite:///proofsource_v5.db` (local development) |
| `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` / `DB_POOL_RECYCLE` | Connection pool per uWSGI worker (ToolsDB allows few connections per tool) | `2` / `3` / `280` s |
| `PROOFSOURCE_SUPER_ADMINS` | **Permanent** tool admins, comma-separated, matched exactly (canonical username). More tool admins can be added in the UI (`tool_admins` table). | `MS Sakib` |
| `PROOFSOURCE_BACKUP_DIR` | Where backups/snapshots go (created 0700, files 0600) | `~/proofsource_backups` |
| `PROOFSOURCE_SNAPSHOT_HOURS` | Interval between automatic DB snapshots | `12` |
| `PROOFSOURCE_SNAPSHOT_KEEP` | Number of snapshots kept | `21` |
| `PROOFSOURCE_JSON_BACKUPS_KEEP` | Server-side JSON copies kept per contest | `10` |
| `PROOFSOURCE_FORCED_SYNC_SECONDS` | Minimum gap between two forced syncs of a contest | `30` |
| `PROOFSOURCE_SYNC_SECONDS` | Longest a sync may run inside one web request; the next request carries on (`0` = no limit) | `25` |
| `PROOFSOURCE_MAX_UPLOAD_MB` | Largest accepted request (backup restore; the file is parsed in memory, so keep it modest) | `32` |
| `PROOFSOURCE_PROXY_HOPS` | Proxies in front of the tool whose `X-Forwarded-For/Proto` are trusted (Toolforge ingress = 1); `0` = trust none | `1` |
| `PROOFSOURCE_PHONE_LEADERBOARD` | `table` brings back the old sideways-scrolling leaderboard on phones (default: cards) | `cards` |
| `PROOFSOURCE_INSECURE_COOKIES` | `1` only for local http development | — |

---

## 3. Authentication (OAuth 2.0)

1. `/login` → redirect to `…/oauth2/authorize` with `client_id`, `redirect_uri`, random `state`.
2. User approves on Meta → `/auth/callback?code=…&state=…` (`/oauth-callback` is an alias).
3. Server checks `state`, exchanges `code` at `…/oauth2/access_token`, reads the username from `…/oauth2/resource/profile` (fallback: `api.php?meta=userinfo`).
4. Tokens are stored **server-side** in `oauth_logins` (they are too long for a cookie), **encrypted** (Fernet, key derived from `SECRET_KEY`); the cookie only holds a random `login_id`. Login records expire server-side after 30 days and are never copied into snapshots.
5. Access tokens are refreshed automatically with the refresh token when expired.
6. The authorization request uses **PKCE** (S256) in addition to the `state` check.
7. Wiki edits use `Authorization: Bearer <token>` against each wiki's `api.php`.
8. **Back to where the visitor was:** the login links store the current path in `sessionStorage` (`ps_after_login`, set by `rememberPlace`). The callback always redirects to `/`; the first script of the page then goes on to the stored path when the session is logged in, the path is a `/contest/…` or `/central/…` address and less than 10 minutes have passed. Nothing about the destination travels through the OAuth request.
9. A login that cannot be completed (cancelled or refused on Meta, `state` mismatch, failed token exchange, login record not saved) answers with a small fixed page (`_notice`, §5.6a), never with text taken from the request.

Toolforge requirement: `~/www/python/uwsgi.ini` with `buffer-size = 65535`; otherwise uWSGI drops the long callback request ("upstream connect error … connection termination").

---

## 4. Data model (`models.py`)

| Table | Model | Key fields |
|---|---|---|
| `contests` | `Contest` | slug, title, wiki_domain, start/end (UTC), proofread/validate/max_bonus points, jury_mode (`in_app_validate` / `accept_reject`), reject_action (`hold_batch` / `instant_revert`), admins, juries, excluded_users, approval_status, **review_enabled**, **bulk_review_enabled**, **review_assignment** (`open`/`equal`), **submission_mode** (`auto`/`enroll`/`manual`), **allow_custom_points**, announcement_en/bn, last_backup_at, sync_started_at, hub_id, delete_requested_by/at/reason, **deleted_at/by** (trash) |
| `index_books` | `IndexBook` | contest_id, title, base_name, total_pages, custom_points, excluded_pages, is_active, optional own start/end window, **skipped_revs** (revisions of pages that earn nothing, §5.2) |
| `contest_pages` | `ContestPage` | contest_id, book_id, page_number, page_title, wiki_level, proofreader, validator, proofread_rev_id/time, review_status (`unproofread`/`eligible`/`pending_review`/`accepted`/`needs_fix`/`rejected`/`reverted`), **reverted_from / revert_reason / reverted_at**, reviewed_by/at, base/bonus points, jury_note, jury & user locks, **last_rev_id** (incremental sync), **assigned_to** (equal review) |
| `hubs` | `Hub` = **Central contest** | slug, title, description, link, start/end, approval_status, proofread/validate points, custom_points_policy / bonus_policy / review_policy (`yes`/`no`/`project`), **submission_policy** (`auto`/`enroll`/`manual`/`project`), admins, announcement_en/bn, delete request fields, **deleted_at/by** (trash) |
| `enrollments` | `Enrollment` | contest_id, username — participants who enrolled (semi-automatic submission) |
| `tool_admins` | `ToolAdmin` | username, added_by — tool admins added from the UI (on top of `PROOFSOURCE_SUPER_ADMINS`) |
| `tool_settings` | `ToolSetting` | name, value, updated_by, updated_at — tool-wide settings changed from the UI (`lb_<device>`: leaderboard design, `look_<setting>_<device>`: the other appearance settings, `look_open`) |
| `audit_logs` | `AuditLog` | append-only (ORM blocks update/delete); contest_id (no FK, survives deletion), username, action, target, old/new value, details |
| `slug_aliases` | `SlugAlias` | old slugs keep working after a slug change (301 redirect) |
| `oauth_logins` | `OAuthLogin` | server-side OAuth tokens |
| `user_renames` | `UserRename` | wiki_domain, old_name, new_name, renamed_at, log_id, source (`log` / `revision`) — accounts renamed on a wiki (§5.9) |
| `rename_scans` | `RenameScan` | wiki_domain, scanned_until, checked_at — how far each wiki's rename log has been read |

On MariaDB every table is created as `utf8mb4` with the **binary** collation `utf8mb4_bin`, so text comparisons behave exactly as on SQLite (the default `*_ci` collations would merge "José" and "Jose" into one leaderboard entry). Revision ids are `BIGINT`.

**Migration** (`migrate_schema()`): runs on the first request. Creates missing tables, then `ALTER TABLE … ADD COLUMN` for any missing column and creates missing indexes. Never drops or rewrites data, so old databases upgrade in place.

Indexes for scale: `(contest_id, review_status)`, `(contest_id, proofreader)`, plus single-column indexes. `(book_id, page_number)` is **unique** (`uq_cp_book_page`): a page can be recorded once per book, whatever two workers do at the same moment. On an older database the migration first removes duplicate rows (keeping the one with a review decision), then creates the index.

---

## 5. Core logic

### 5.1 Proofread eligibility (`wiki_engine.analyze_page_history`)
Uses the page's **full revision history** (oldest → newest, read to the end, see §5.2):

1. The page must be **below Proofread (level < 3) when the contest starts** (book window if set, else contest window), and a claim must fall inside the window. Pages that are proofread/validated at that moment never earn proofread credit. A page proofread earlier but reopened *before* the contest is open again: claims made before the start are dropped from the stored `claims`, and only text changes made inside the window count for it. Text is compared by content (`_content_key`), never by size, so a same-size substitution is a change.
2. Every change from below Proofread to Proofread is a *claim*. A claim counts only if its proofreader **changed the page text themselves** since the page was last opened (created, or set below Proofread) — in that edit or an earlier one. Only flipping the status on text written by others does not count.
3. Credit goes to the **last claim inside the window**. Validated → Proofread is not a reopening and never moves credit.
4. Who reopened the previous claim is recorded (`resolve_claims`; the caller passes the contest's juries + admins as `trusted`; changing them has the pages it can matter for read again, `forget_reopened_revs`): its own proofreader or a trusted user → `credit_note='reopened'`; anyone else → `'takeover'` (flagged in the UI, logged as `credit_moved`, back to `pending_review` when review is on). A status-only claim after an outside reopening gives the credit back to the earlier proofreader (`'restored'`); after a trusted reopening it earns nothing. Columns: `credit_note`, `prev_proofreader`, `reopened_by`.
5. The page must still be Proofread/Validated now.
6. Validation credit is separate from proofread credit: the first-ever 3 → 4 change must be inside the window, by someone other than the proofreader, and the page must still be level 4. It counts even if the page was proofread before the contest. Such pages are stored as **validation-only rows** (`review_status='unproofread'` + `validator`, `wiki_level=4`), so they never enter the review queue or proofread stats; the leaderboard adds `validated × validate_points` automatically.
7. **Nobody reopens and re-claims a page themself**: each claim records `opened_by` (who set the page below Proofread before it). A claim whose proofreader is its `opened_by` is not a claim; the reopening is undone and the earlier claim stands with `credit_note='self_reclaimed'` (or, with no earlier claim — e.g. a page proofread before the contest — nobody earns it, reason `self_reopened`). Applies to everyone, trusted users included. When the earlier claim belongs to someone else and the self-reopened claim is inside the window, `resolve_claims` also returns `needs_decision` and `dispute = {first, second}` (`{user, rev, time}` each): the sync stores the page as `review_status='held'` (0 points, never reviewed, `credit_dispute` JSON with a `key` of the two revision ids). `POST /api/contests/<id>/pages/<pid>/credit-decision` (`choice` = `first` | `second` | `none`; contest admins/reviewers who are not one of the two) sets `credit_decision`: `first`/`second` list the page for that person (`credit_note='decided'`, then reviewed as usual), `none` reverts it with `revert_reason='no_credit'`. The page is also held when the earlier claim only flipped the status, or its owner is excluded or a bot, while the self-reopened claim changed the text; nobody who may not earn points can be chosen (`cannot_earn`). The same two people reopening the page once more, anyone doing so after the end, a later status-only claim that gives the page back, or the page being below Proofread for a while leave the dispute (and its decision) as it is. Later syncs apply the stored decision while the dispute key is the same; a different key holds the page again; a page no longer in dispute is listed as usual and loses `credit_dispute`. Audit actions `credit_held`, `credit_decided`.
8. A revision without a `<pagequality>` tag keeps the previous level (wscontest skips such revisions too).

9. **A page the tool itself raised is no claim**: older versions raised a page below Proofread when a reviewer accepted it (after a rejection had set it back). Such a revision (its edit summary starts with `ACCEPT_SUMMARY`) leaves the last claim as it is. The same summary, with this contest's title, tells the sync that the first validation was made in the tool (`validation_summary`, §5.3).
10. A page whose credited proofreader's user name is hidden on the wiki earns nobody anything (`hidden_user`), decided and accepted pages included.
11. **After the end, the work done inside the contest stands**: a claim outside the window on a page that has a standing claim from inside it is passed over when it changed no text, or when it is by the standing claim's own proofreader. Somebody set the page back to Not proofread after the end and its status was only put right again, so the page stays with whoever earned it. New text by somebody else after the end still earns nobody (`reverted`); a page first proofread after the end is `first_proofread_outside_window`.

### 5.2 Sync (`sync_book_with_wikisource`, `sync_contest_books`)
- Lists pages with `generator=allpages` in the Page namespace (prefix `Book/`).
- **Incremental**: if a page's latest revision id equals the stored `last_rev_id`, it is skipped (no history fetch).
- **Never destructive on failure**: the fetch returns `(results, complete)`. Pages missing from an incomplete listing are not reset; a network error on one page skips that page.
- Bots (wiki `bot` group) and excluded users are filtered at sync time.
- A per-contest lock (`sync_started_at`, 10 min) prevents two workers syncing the same contest. It is taken with one conditional `UPDATE`, so two workers starting at the same moment cannot both get it.
- Changing the contest/book window clears `last_rev_id` (`forget_page_revs`), so the next sync re-checks every page.
- **Moving the end.** Contest admins (central admins for a central contest) may move the end earlier or later at any time, also into the past or after the end, while the contest is not closed; once it has begun the start moves only after a warning is accepted (`confirm_start_change`). A book's own window is kept inside the contest's (`IndexBook.window` clamps it). A listed page whose only claims now fall outside the window becomes `reverted` with `revert_reason='outside_window'` (it keeps its bonus; reverted pages count nothing). If the window later covers it again and it is the same proofread revision of the same proofreader, it returns to its previous status (`reverted_from`) instead of going back to review (`page_restored`, details `dates_changed`).
- **An exclusion taken back.** The same holds for every reason in `KEEPS_DECISION` (`outside_window`, `ineligible`, `excluded`): when a user, or a page of a book, is excluded and included again, the pages come back with their decision, reviewer, note and bonus (`page_restored`, details `exclusion_removed`), as long as it is the same proofread revision. A page that had been set back on the wiki (`not_proofread`) takes the reason that holds now once it is excluded or Proofread again, and its `reverted_from` becomes `pending_review`: that decision does not come back, the page is reviewed afresh.
- **A book removed with its points kept** (`is_active = False`) is not read from the wiki any more, but the rules of the contest still hold for the pages it left behind (`settle_kept_books`, run by every sync and when such a book is edited; no wiki needed): a page of an excluded user, a page excluded in that book, and a page whose proofread lies outside the dates are put aside (`excluded` / `outside_window`) and come back with their decision when the rule is taken back. Without it the leaderboard, which never shows an excluded user, and every other number would disagree.
- `GET /api/contests/<id>` returns **cached** data instantly; the frontend calls `POST /sync` in the background when data is stale (> 5 min).
- **Time slices:** a sync inside a web request stops after `PROOFSOURCE_SYNC_SECONDS` and answers `partial: true` (the contest's `last_synced_at` is cleared, so it counts as stale). Books are taken oldest-synced first (`index_books.last_synced_at`) and pages already read keep their `last_rev_id`, so the next call continues instead of starting again; the frontend simply calls `/sync` until it is no longer partial. Adding or editing a book uses the same limit.
- **Pages that earn nothing** (proofread, but not inside the rules) have no row; their revision id is kept in `index_books.skipped_revs`, so their history is read again only when they are edited or the rules change (`forget_page_revs`, used by every window/exclusion change and by `rescan`).
- **Safety:** a wiki whose namespaces could not be read, an empty listing for a book with listed pages, or a listed page without revisions makes the sync incomplete (nothing is reverted). If the bot check fails, changed pages are left for the next sync instead of being listed. Page rows are read after the wiki requests, so a review decision made meanwhile is not overwritten.
- **Scheduled sync:** `python3 manage.py sync` syncs every approved contest that is running or ended less than 25 hours ago (the manual-submission grace period), with no time limit, and reads the rename log of every wiki first. Run it from a Toolforge scheduled job (§9) so leaderboards stay fresh without anyone having the page open.
- **Histories:** a page's history is read to its end, 50 revisions at a time, without holding it in memory (`iter_revision_history`). A page with more than 5000 revisions is skipped and the sync reported as incomplete, rather than judged on a partial history.

### 5.2a Page lifecycle and submission modes
| Status | Meaning | Counted |
|---|---|---|
| `unproofread` | placeholder (e.g. a page reservation) | no |
| `eligible` | meets the rules (§5.1) but not submitted yet — enrol/manual modes | no, not visible |
| `pending_review` / `accepted` / `needs_fix` / `rejected` | listed in the contest | per review rules |
| `reverted` (shown as *Rejected*, or *Rejected automatically* in contests with review) | was listed, then stopped qualifying (set back to *Not proofread*, no longer meets the rules, or excluded by admins) | 0 points, never reviewed, kept forever |

- **auto:** eligible pages go straight to `pending_review` (the original behaviour).
- **enroll:** only pages of enrolled participants (`enrollments`) do; `POST /enroll` also lists the participant's pages that were already waiting.
- **manual:** pages wait as `eligible`; the proofreader lists them with `POST /submit` (only their own pages; open until 24 h after the end).
- Changing the mode re-applies it to waiting pages (`apply_submission_mode`). A central contest can force the mode on all projects.
- A listed page that stops qualifying becomes `reverted` (`_drop_page`): points 0, removed from review queues and locks, `page_reverted` audit entry by `ProofSource (sync)`. If it is proofread again it returns to `pending_review` (`page_restored`). Unsubmitted `eligible` pages that stop qualifying are simply reset. A `rejected` page that is set back on the wiki stays rejected. A reviewed page (accepted, rejected, needs fix) whose proofread revision is newer than the review goes back to `pending_review`, whether or not a sync saw the page set back in between. Accepting a page that is below Proofread on the wiki by now is refused (`not_proofread`); it is never raised in the reviewer's name.

### 5.3 Points & leaderboard
- Book points = custom points (if allowed) else the contest default.
- Review mode: points count when `accepted`. Non-review mode: `pending_review` also counts.
- Validation points only when `validate_points > 0` and the validation was made inside the contest's dates. A validation made through the tool (`validated_in_tool`) earns points only if `jury_gets_points`, whoever the reviewers are now: a result never changes because somebody leaves the list. Only the first validation a page ever had counts, so accepting a page that was set back and redone leaves it as it was.
- People equal in points, accepted and proofread pages share a place (1, 2, 2, 4): `rank_rows` sets `rank` for the contest and central boards, the CSV and the personal pages; the page shows that number, never the row's position.
- Page numbers may be written in the wiki's own digits (`পাতা:Book.pdf/১২`): `page_number_of` reads every script, `page_title_for` writes the wiki's own.
- A sync whose contest or book settings change while the wiki is being read stores nothing (`RulesChanged`) and is done again.
- All statistics are **SQL aggregates** (GROUP BY), never loading all rows; tested to 100 000 pages (dashboard ≈ 0.3 s).

### 5.4 Review
- Queue: excludes the reviewer's own pages (backend-enforced) and pages locked by another reviewer (10-minute lock). It exists only for an approved contest: before that `jury/next-page` answers `contest_awaiting_approval` and `can_decide_credit` is false.
- Decisions: `accepted`, `needs_fix`, `rejected`, `pending_review`. The review panel offers two: Accept and Reject. Outside the panel a rejected page is one that "needs a fix": `rejected` and `needs_fix` (`NEEDS_FIX_STATUSES`) are counted, filtered, labelled and messaged as one, and an edit after the review sends either back to the reviewers. Only `rejected` follows `reject_action` on the wiki; the batch revert skips pages edited after their review. Duplicate submissions are ignored, unless the wiki edit that belongs to the decision failed: then the same decision tries it again. Nothing is stored once the contest is closed, even by a request that began before.
- `in_app_validate`: accepting also edits the page to Validated on Wikisource (Bearer token). `instant_revert`: rejecting sets the page back to Not Proofread.
- **Equal distribution** (`review_assignment = equal`, `assign_pending`): target = ceil(total reviewable / reviewers). Already-reviewed pages count toward each reviewer's share. Pending pages are assigned in book/page order, keeping consecutive runs per reviewer. A page is never assigned to its own proofreader: with nobody else to give it to it stays unassigned (an admin can take it) until another reviewer is added. The same holds for a conflict of interest (`review_conflicts`, one `Reviewer > User, User` per line, set by an admin and shown only to admins): it works both ways, in every distribution mode and for admins too (`conflict_keys`: queue, single and bulk review, locks, credit disputes); renames and backups carry it, and decisions already made stay. Runs after every sync and re-balances when the mode, reviewer list or review flag changes. Reviewers see only their pages; admins can switch to "All". The number on the Review button is `my_review_stats.waiting`: the pending pages the panel opens with (`review_scope`: the reviewer's own share in equal share, also for an admin who is in the reviewers list), never the reviewer's own pages. The reviewer statistics carry `waiting` per reviewer in this mode (the pages assigned to them that are still pending), shown as a column.
- **Bulk review** (if enabled): select pages in the queue (Shift+click range); admins can select all pages matching a filter (e.g. one participant). Processed in chunks; each page commits separately, so partial failure keeps successes.
- Instant next page: the next page is prefetched (`peek=1`) and shown immediately; `/jury/lock` locks it; the UI rolls back if the server refuses.

### 5.5 Central contests (central control panel)
- A `Hub` owns shared rules: dates, points per page, validation points, and three policies (`custom_points_policy`, `bonus_policy`, `review_policy`: `yes` / `no` / `project`).
- On create/config, `sync_children` creates **one child Contest per selected project** with its project admins. `apply_central_rules` forces dates, points and the policies onto each child; `locked_fields` tells the UI which fields a child admin cannot change.
- Created by the tool admin or a sysop of any selected wiki → approved immediately; otherwise pending until one of them approves. Approval cascades to children. A rejection (of a single or a central contest) is confirmed in the UI first and is not final: `can_approve` is also true for a `rejected` contest, which is served only to its admins and approvers (`can_see_contest`, `can_see_central`; 404 for everyone else, on every route of the contest: `live_contest` checks it) and shows them a notice (`contestRejectedHelp`). A rejected central contest and its projects are seen by the same people: the central admins, the admins of any of its projects, and the approvers (seeing is not managing). Whatever edits a wiki needs an approved contest, also a talk-page message and "set the rejected pages back" (`contest_awaiting_approval`). A central contest with a closed project cannot be rejected (`409 contest_closed`).
- A project with recorded pages cannot be removed from a central contest, and none can once the contest has begun (projects can still be added).
- Central page: combined leaderboard (same username across wikis = one person), included projects, statistics, WikiTable result generator.

### 5.6 Permissions
| Role | Determined by | Can |
|---|---|---|
| Tool admin (super admin) | `PROOFSOURCE_SUPER_ADMINS` (permanent) + `tool_admins` table | everything; deletes contests on request (trash); manages the tool-admin list and the appearance defaults; DB snapshots through the API only (`/api/admin/snapshots`: the interface has no button for them) |
| Wiki sysop | wiki `sysop/bureaucrat/steward` group | auto-approved contests on that wiki; approves or rejects pending contests, and can approve a rejected one later |
| Contest admin | creator or `admins` list | configure, books, close/reopen, backup/restore, audit log, request deletion |
| Reviewer (jury) | `juries` list | review queue, bulk review (if enabled) |
| Participant | logged-in user | reserve a random page, view own pages |

Every permission is checked in the backend; the UI only hides buttons. Tool admins are matched by exact canonical username (first letter case-insensitive, rest exact), so a look-alike account cannot become tool admin.

### 5.6a Security model
- **Wiki allowlist:** a contest's wiki must match `^([a-z0-9-]+\.)?wikisource\.org$`, checked on create, on config change and again in `wiki_engine.get_api_url()` before any request. No request (and no OAuth token) ever goes anywhere else. Moving a contest to another wiki sends it back to *pending approval* unless the user is an admin there.
- **CSRF:** every non-GET request needs the session's token in `X-CSRF-Token` (the page gets it in `window.PS_INITIAL`, refreshed by `/api/session` and `/logout`); cross-site requests (`Sec-Fetch-Site`/`Origin`) are refused.
- **Headers:** CSP with a per-request nonce (`script-src 'self' 'nonce-…' 'unsafe-eval'` — the eval is needed by Vue's in-browser template compiler), `frame-ancestors 'none'`, `X-Frame-Options`, `nosniff`, HSTS, `no-store` for the API.
- **No third-party assets:** Vue and DOMPurify are served from `static/vendor`, the CSS is built locally, and fonts are the system fonts plus self-hosted Bangla fonts (`static/fonts/`) — no visitor data reaches a CDN.
- **Output:** wiki-rendered HTML is sanitised again with DOMPurify; announcement markup is escaped before the few wiki-link conversions; links shown from user input must be `http(s)`.
- **Backups:** signed with HMAC-SHA256 (server secret); only signed files of the same contest can be restored by contest admins (the tool admin may restore legacy/unsigned files). Approval, creator, wiki and slug are never taken from a backup.
- **Exports:** CSV cells that a spreadsheet would run as a formula (`=`, `+`, `-`, `@` first) are prefixed with an apostrophe (`backup_engine.csv_safe`).
- **Abuse limits:** forced syncs, page reservations (login required), previews, restores, backups and contest creation are rate-limited per user; numeric/enum inputs are validated (400, never 500); text fields are length-capped.
- **Robust parsing:** the page-quality parser is linear-time (the old regex could be frozen by one crafted wiki page).
- **Need to know:** the contest payload carries `excluded_users` only for the contest's admins (an empty string for everyone else), and likewise the deletion request, the backup dates and the backup reminder.
- **Error pages:** outside the API, a wrong address (404), a failed or cancelled login, an oversized upload (413) and a server error (500) answer with `_notice`: a small page with one fixed English sentence and a "Back to ProofSource" link. Nothing from the URL is ever rendered. The API answers the same cases with JSON (`not_found`, `server_error`, `upload_too_large`).

### 5.6b The list of Wikisource wikis
- Nothing in the tool names the wikis it supports. `wiki_engine.list_wikisources()` reads Meta-Wiki's site matrix (`action=sitematrix`), keeps the open, public sites whose code is `wikisource` plus the multilingual `wikisource.org`, and caches the result per worker for 24 hours. A newly created Wikisource therefore appears in the contest form by itself, at the latest a day after it is created.
- If Meta cannot be reached, the last good list is served; right after a restart a short built-in list is used and Meta is asked again ten minutes later. The frontend keeps the last live list in `localStorage` (`ps_wikis`).
- The chooser (`WikiPicker`) opens the whole list with a search box: a language code or a name filters it and Enter picks the best match. The form also has **Other Wikisource**: a box for the language code alone, with `.wikisource.org` fixed beside it. The only rule, in the browser and in the backend, is the allowlist pattern of §5.6a, so a contest can be set up on a wiki that is not in the list yet.
- Namespace names (Page, Index) are never hard-coded per wiki: they come from the wiki's own `siteinfo` (`get_namespace_prefixes`).
- A contest that already has recorded pages cannot be moved to another wiki (`wiki_has_data`).

### 5.7 Data safety
- JSON backup per contest (with SHA-256 checksum and record counts). A server-side copy is saved on every download.
- Restore: validated first (format, version, checksum, counts, same contest, same wiki), then safety JSON + DB snapshot, then a single transaction.
- Automatic snapshots every 12 h, last 21 kept, stored outside the app folder (private permissions); file lock so only one worker snapshots. SQLite: online backup API copy, integrity-checked, with the OAuth table emptied. MariaDB: gzip'd JSON dump of every table except OAuth logins, restorable with `python3 manage.py copy-db --from <dump> --to <url>`. Run `python3 manage.py snapshot` from a Toolforge scheduled job for snapshots independent of web traffic (ToolsDB itself is not backed up by WMCS).
- Backup reminder: after 7 days without a backup, plus a special reminder if never backed up after a month.
- Audit log is append-only and visible only to contest admins.
- Deletion: a contest admin requests it; the tool admin executes it. A JSON backup is saved first and the audit entry remains.

---

### 5.8b Rule changes re-check stored pages

A sync skips pages whose latest revision it has already read, so a page decided by older rules would keep that decision forever. `app.RULES_VERSION` is raised with every rule change that can decide a page differently; `contests.rules_version` stores the version a contest's pages were decided with. When a sync of an open contest finds an older (or empty) version it calls `forget_page_revs` once and stores the new version, so all pages are read again (over several time-sliced syncs if needed). New contests start at the current version; a restored backup is checked again. Closed contests are never touched; reopening one catches up. The version is 3 now. Version 1 brought the rules for pages proofread again (the last proofreader earns the page; self-reopened pages are held for a decision); version 3 the rule that a page set back after the end and marked Proofread again without new text, or by its own proofreader, stays with its proofreader (§5.1, item 11).

### 5.9 Renamed accounts
A wiki shows every revision of a renamed account under the new name. ProofSource keeps one identity per person, the new name:
- **Rename log:** `sync_user_renames(domain)` reads `list=logevents&letype=renameuser` (global renames are logged on each wiki where the account exists) incrementally from `rename_scans.scanned_until`, at most every 10 minutes per wiki, before each contest sync and from `manage.py sync` for every wiki with a contest. Each entry is stored once (`user_renames`, deduplicated by log id), oldest first, so A → B → C ends at C.
- **Applying a rename** (`apply_user_rename`) moves the old name to the new one in all of the wiki's contests, closed and ended ones included (names only, never results): page proofreader, validator, reviewer, assignment, locks, reservations, credit notes; enrolments (merged if both names enrolled); the admin, reviewer and excluded-user lists and the `*_by` fields; the people of their central contests; tool admins and open logins. Rows written after the rename (`proofread_time` / `reviewed_at` later than the rename) stay with whoever holds the old name now. Each changed contest gets a `user_renamed` audit entry.
- **Without the log** (not readable yet): the same proofread revision under a different name is a rename, not a takeover, when the wiki says the old account no longer exists (`_detect_renames_in_listing`, `source='revision'`). It runs before the pages are compared, so the review is kept and nothing is logged as `credit_moved`.
- Old links `/user/<old name>` and the notice routes resolve the current name (`renamed_name`). A root tool admin from `PROOFSOURCE_SUPER_ADMINS` keeps the rights under a new name taken from a rename **log** entry (never an inferred one). (Renames the backup already contains, up to its `last_rename`, are not applied again.) A restored backup has every known rename applied again, and the central rules re-applied.

### 5.x Closing a contest
`Contest.closed_at` / `closed_by` (POST `/api/contests/<id>/close` `{closed: bool}`, contest admins + tool admins, logged as `contest_closed` / `contest_reopened`). While closed: `sync_contest_books` / `sync_book_with_wikisource` return without touching anything, the routes that change results (books, enroll, submit, jury submit, bulk review, batch revert, restore) answer `409 contest_closed`, `locked_fields` returns `CLOSED_LOCKED_FIELDS` so the config route ignores result-changing fields, central-contest rule changes skip the project, and `manage.py rescan` skips it. Reopening clears `last_synced_at` so the next visit catches up. Only an approved contest can be closed (`contest_awaiting_approval` otherwise). While it is closed `can_approve` is false and `/approve` answers `409 contest_closed`, so a closed contest is reopened before its approval changes; for the same reason a central contest with a closed project cannot be rejected.

## 6. HTTP routes (summary)

Pages (all render `index.html` with `window.PS_INITIAL` for instant direct links): `/`, `/contest/<lang>/<slug>`, `/contest/<lang>/<slug>/me`, `/contest/<lang>/<slug>/user/<name>`, `/central/<slug>` (`/hub/<slug>` → 301). A contest or central address that does not exist (any more) still renders the app, which shows `contestNotFound` and the home page; any other unknown address gets the small error page (`_notice`, §5.6a), after a trailing slash has been taken off (`/contest/bn/x/` redirects to `/contest/bn/x`).

Auth: `/login`, `/auth/callback`, `/logout`, `GET /api/session`.

Wikis: `GET /api/wikis` (the list of Wikisource wikis, see §5.6b); `GET /api/wiki/index-search?wiki=&q=` (index names starting with `q`) and `GET /api/wiki/index-info?wiki=&title=` (exists? page count), both for logged-in users, used by the book adder.

Submission: `POST …/enroll`, `GET …/my-eligible`, `POST …/submit`.

Tool admins: `GET/POST /api/admin/tool-admins`, `DELETE /api/admin/tool-admins/<name>`. Appearance (tool admins only): `GET/POST /api/admin/appearance` sets the tool-wide defaults, body = `{"phone": {setting: value}, "desktop": {…}, "open": [designs visitors may choose]}`, any part of it (settings: `LOOK` in `app.py`); `POST /api/contests/<id>/appearance` sets one contest's own, same form, for the settings in `LOOK_CONTEST` (`""` = follow the tool).

Contests: `GET/POST /api/contests`, `GET /api/contests/<id>`, `POST …/sync`, `POST …/config`, `POST …/approve`, `POST …/close`, `POST …/books`, `POST …/books/<bid>/update|remove`, `POST …/reserve-page`, `GET …/user/<name>/pages`, `GET /api/contests/by-slug/<lang>/<slug>`.

Review: `GET …/jury/next-page` (filters: book_id, status, contributor, scope, page_id, peek), `POST …/jury/lock|preview|submit`, `GET …/bulk/candidates`, `POST …/bulk/review`, `POST …/batch-revert`.

Data: `GET …/export-csv`, `GET …/backup.json`, `GET …/backup-pages.csv`, `POST …/restore/validate`, `POST …/restore`, `GET …/audit`, `GET/POST /api/admin/snapshots`.

Deletion: `POST/DELETE …/delete-request`, `POST …/delete` (contest and central) — these move the contest to the **trash**.

Trash (tool admin only): `GET /api/admin/trash`, `POST /api/admin/trash/restore`, `POST /api/admin/trash/purge` (one item, or `{"all": true}`). Items older than 7 days are removed for good by a throttled sweep on incoming requests.

Messages to proofreaders (reviewers/admins): `GET …/user/<name>/notice` (pages that need a fix / were not accepted, as editable wikitext) and `POST …/user/<name>/notice` (posts a new section on `User talk:<name>` and marks the pages, so they are not offered again until they get a new decision).

Central: `GET/POST /api/central`, `GET /api/central/<slug>`, `POST /api/central/<slug>/config|approve`.

Errors return `{"success": false, "error_code": "...", "error": "..."}`; the frontend translates `error_code`.

---

## 7. Frontend (`templates/index.html`)

- Single Vue 3 app (no JavaScript build step; Vue and DOMPurify are vendored in `static/vendor`). Views: `home` (status tabs, search, language/project filter, central contests as a collapsible tree), `contest`, `edit_config` / `create`, `jury` (review panel), `userpages`, `central`, `central_form`.
- **i18n**: the strings live in `translations/<code>.json` (`en.json` is the fallback and the reference). `app.py` reads them once (`TRANSLATIONS`). `render_spa` loads only English plus the visitor's language (cookie `ws_lang`; on a first visit the first language of the browser's `Accept-Language` that the tool has, given to the page as `lang_hint`, else English) as scripts, `/i18n/<code>.js` → `window.PS_I18N`, and injects the language list (`languages`) and a content hash (`i18n_version`); any other language is fetched on demand from `/i18n/<code>.json?v=<hash>` (immutable cache when the hash matches) when the visitor picks it in the header menu, so the page stays small. `applyLang` sets `<html lang dir>` (right-to-left for ar/fa/he/ur) and the cookie. Digits follow the language (`NUMSYS`: Bangla/Assamese ০–৯, Marathi/Sanskrit देवनागरी, Persian ۰–۹, everything else 0–9) and dates use `Intl.DateTimeFormat` for the language's month names (Gregorian, Latin digits unless the language writes its own). The template has no hard-coded UI text. A few texts are fixed in `app.py` and not translated: the draft of the talk-page message (`NOTICE_TEXT`: Bangla on bn.wikisource, English elsewhere), the small error pages (`_notice`, English), the column headings of the CSV exports and the edit summaries written to the wiki (English). To add a language, copy `en.json` to `<code>.json`, translate it, and add the code to `_LANGS` in `i18n_tools.py` (use the wording of that language's own Wikisource/ProofreadPage for page levels, Index and Page); a test checks that the menu and the files agree. `python3 manage.py check-i18n` (and `tests/test_i18n.py`) verify that every language has the same keys and `{placeholders}`, that every key the page uses exists, and that every error code the server can send has a message.
- Theme: **light by default**, whatever the browser or OS prefers, until a tool admin sets another default or the visitor chooses (see *Appearance*); applied before first paint. Dark mode uses the same tokens as light mode (`static/src/app.css`), and the template's `dark:slate-*` utilities are mapped onto them.
- The configuration page is split into tabs (`cfgTabs`, `cfgTab`): General, Rules & points, Review, Books, and for an existing contest Appearance (`look`, tool admins only), Close (`status`) and Backup (both for the contest's admins). The first three are one form saved with one button; in the Books tab each book is a row that opens to edit and is saved on its own, and new books go through a checked list (`bookAdd`: suggestions from `index-search`, existence and page count from `index-info`, shared points and dates) and are added one by one with `POST …/books`.
- Saving a contest configuration (create or edit) first opens a compact summary to confirm.
- The browser tab names what is open (`docTitle`: "<title> – ProofSource" on the contest, user-page, review and configuration screens and on a central contest).
- Contest page: under the reviewers (in the header's details) a line lists the contest admins (`contestAdminsShort`: the first six, each linked to their talk page, then "+N"). A rejected contest shows its notice, with the approve button for those who may use it; a contest without books shows `noBooksYet`, with an **Add Book** button for its admins (`openBooksConfig` opens the Books tab). "Pages requiring your revision" shows three pages and the rest on request (`allNeedsFix`), with one line on what to do (`needsFixHow`). A closed contest shows neither this list nor the Review button nor the edit links; before the start there is no Submit and, for visitors, no Sync (`can_submit`, `can_sync`). Until a contest is approved it has no Sync and no Review button (both could only be refused), and a rejected contest shows no countdown.
- User page (`userpages`): the books are sorted by the user's pages and five are shown first (`myBooks`, `allMyBooks`); a page that was put aside shows its `revert_reason`, one's own needs-fix pages an edit link, and the note is preceded by its reviewer's name (a page back in the queue carries neither: `reviewed_by` and `jury_note` are sent only once it is decided again; the review panel shows the old note as "Earlier note" beside the empty field). An empty list offers a sync (`syncThenMyPages` waits for the sync, then loads the list again).
- Review panel: the second tab is the editor only with `jury_mode = in_app_validate`. Otherwise it is called Wikitext (`wikitextView`), its fields are read-only and a link opens the page for editing on the wiki.
- Questions are asked in the tool's own dialog (`confirmBox`), never with the browser's `confirm`/`prompt`: rejecting a contest (`rejectContestConfirm`) and the reason of a deletion request (`confirmBox.input`) included.
- Home: the search matches a contest's title and its project (label and domain); "How it works" links to `README_bn.md` when the interface is in Bangla, else to the README. The results tab has a Copy button for the generated wiki table (`copyText`), as the central page has.
- Buttons: the main action is solid blue (`.ps-btn-primary`); every other `.ps-btn` uses the Codex *normal progressive* look (pale blue fill, blue outline and text). The sync button carries a "Sync" label except on phones narrower than 380 px. The header logo sits in a thin rounded outline (`.ps-logo-tile`).
- Icons for the home-page totals (desktop only) are taken from the Wikimedia Codex icon set (`@wikimedia/codex-icons`, MIT): `cdxIconLive`, `cdxIconArticleCheck`, `cdxIconLogoWikisource`, inlined as SVG.
- Contest header: one card, no separate number cards. Before the start it leads with the countdown (`countdownUnits`), afterwards with the progress: a large percentage beside the title on wide screens, "listed / total" with the percentage at the end of the line on phones (`isPhone`). Every number stands once: the legend of the bar carries its counts, `contestFacts` the rest (participants and proofread pages stand out). How pages get in, the reviewers and the admins are in a `<details>` under the left column. A central contest has the same header (`.ps-head`; the countdown and progress are one part, `core.headprog`, fed by `hd`). Top line (`.ps-head-top`): status chips and the tools (Sync, configuration, event page). The buttons a visitor's roles allow come from one list, `headActions` (enrol or submit, review, own pages): beside Sync and configuration from 640px up, on phones one row under the progress that shares its width, at most one solid button (what to do next), the others outlined or pale. `v-fit-row` keeps the legend and the buttons on one line: smaller type (buttons: no icons), then equal columns (buttons: a second row). The "proofread any page" form (`.ps-work`, book and button as one control) is in the header while the contest runs; who still has to enrol sees that button first (`enrollFirst`). A central contest's numbers (`centralFacts`) stand under the progress bar and its projects (`.ps-projects`) fill the card's whole width; phones show eight, then "+N". Leaving automatic submission may take waiting pages out (`withdraw_listed` → `withdraw_listed_pages`).
- Footer: on phones one centred line, `ProofSource · Created by … · Report an issue` (it wraps centred only on very narrow screens); the Source code/Toolforge/terms links are desktop-only.
- **Page delivery** (speed): `templates/index.html` is the only source, but `_split_page` in `app.py` serves it as a small page (head + empty `#app`), `/ui.js` (the frame around the screens + code) and one `/ui/<name>.js` per screen. A screen is what stands between `<!-- part:NAME if CONDITION -->` and `<!-- /part:NAME -->`; the page loads only the first screen's file, `needPart()` loads the others when they are opened (DOMPurify too, for screens that show wiki text). `<ps-part>` draws a part with the app's own data and methods, so its markup is written as if it stood in the main template; `part:NAME.MORE` is a second piece of the same file and `part:core.X` stays in `/ui.js`. A new view needs its line in `PART_OF_VIEW`; components used in a part are registered globally. All files carry one version: a page opened before an update offers a reload instead of mixing versions. `/ui.js`, `/i18n/*.js` and `/static` files carry a content hash in `?v=` and are cached for a year (`immutable`); fonts too, so **give a changed font a new file name**. A changed template needs a restart, like any code change. `speed_headers` gzips HTML, CSS, JS and JSON (Toolforge's proxy does not compress HTML). The page embeds the session (`PS_INITIAL.session`) and requests its first screen's data itself while the scripts load (`window.PS_FIRST`, used once by `api()`). Markup before `#app` and nothing else may use Jinja. Leaderboard rows use `v-memo`: **a row that shows a new value must list it there**, or it will not be redrawn.
- **Phone tables** (`<640px`): every wide table carries `ps-stack` (CSS in `static/src/app.css`) and each cell a `data-label`, so rows become cards without a second template. `ps-lb` is the leaderboard card (rank, name, points, then count chips; zero counts hidden via `.ps-zero`; in `ps-ranked` lists the rank hangs in the left padding so the name and every chip line share one left edge; a row with at most 3 chips moves them next to the name on one line when it fits, decided per row by `fitLb`, but a two-line row between one-line rows sends every row to two lines; one-line chips are left-aligned in columns). The central leaderboard's classic design is a plain table at every width (`ps-ctable`: #, name with the project codes as `ps-code-tag`s, proofread, accepted, points).. The central page's title is plain text (the Event page button carries the link); a single contest's title stays linked., `ps-up` the user-page card (page name, status and points on one line, the reviewer's note only when present). Long page names are shortened on phones by `shortPageTitle` (2–3 words, `…/<number>`). The two main leaderboards can go back to the old scrolling table with `PROOFSOURCE_PHONE_LEADERBOARD=table` (server flag → `PS_INITIAL.phone_leaderboard` → `lbCards`).
- **Back/Forward**: every in-app step is a history entry. `navSnap()` describes the screen (view, contest/central, tab, user page); a watcher on `navKey` pushes an entry with that snapshot (or goes `history.back()` when an in-app button returns to the previous step), and `navPop` restores a snapshot on Back/Forward (re-opening the contest, user page, review panel or form when needed, and the scroll position). Code never calls `pushState` itself.
- Header on phones: the "ProofSource" wordmark always stays. A logged-in user is a plain icon (name and Logout in its dropdown); logged out, the Login button shows its text. On wider screens `fitUserMenu` shrinks the header in steps (name + Logout; name + dropdown; tool admins' links into the dropdown; icon; "new …" links into the dropdown), so links never wrap or run under the buttons. Only one measurement runs at a time (a counter drops stale runs), because resize and font events arrive together on real phones. With large text (`data-ps-size` l/xl) the wordmark is never hidden by CSS: `fitUserMenu` first shrinks the wordmark and header buttons (`.is-small`), and only if that still does not fit does the wordmark give way.
- **Leaderboard designs** (a central contest follows the tool's choice; the designs are one part, `core.lbmob`): `LB_DESIGNS` in `app.py` and in the template must list the same names (a test compares them). The tool-wide choice is in `tool_settings` (`lb_phone`, `lb_desktop`; until set, `table` on phones and `classic` on computers), a contest's own one in `contests.lb_phone` / `lb_desktop` (NULL = follow the tool) and its other settings in `contests.look` (JSON); `lbDesign` picks the one for the screen (phone = below 640 px): the visitor's own choice if that design is open to them, then the contest's, then the tool's. The podium and "your rank" (`part:core.lbtop`) work above every design and above a central contest's table; so does the points race (`race`: rows get `ps-race` and `--w`, their share of the first place's points; the `race` design always has it). `fitLegend` breaks the icon key into balanced lines on phones, each stretched to both margins; wider screens centre it. `classic` is the table with the `ps-lb` phone cards described here; the others share the `.ps-lbm.d-<design>` markup and CSS. They are looks only: a closed contest can change them, contest backups do not carry them. To add one: both lists, an `lbd_<name>` text in every language, and its CSS.
- **Appearance**: `LOOK` in `app.py` lists every setting, its default and its values; every setting has a value for phones and one for computers. `PS_INITIAL.look` carries the tool's defaults. A visitor's own choices are in localStorage (`ps_look`, `{phone, desktop}`; the older flat form, `ws_theme` and `ps_text_size` are still read and count for both). `look` in the template is the set for this screen: tool, then the open contest, then the visitor. The panel, the Tool settings screen and the **Appearance** tab of a contest's configuration (tool admins only) share the `LookForm` component.
- Leaderboard cards (`classic`): rows with 4+ counts are always two lines. The short rows (≤ 3 counts, no per-project line) decide together in `fitLb`: all on one line (`ps-one`) when every one of them fits, otherwise all on two lines. In the one-line state the name column takes the free space, so the counts sit right next to the points; each count column (1st, 2nd, 3rd) and the points column get the width of the widest one in the list, so a two-digit number never shifts its neighbours. It is re-measured on resize, font load and text-size change, so a smaller text size can bring them to one line and a larger one sends them to two.
- Form validation: `validateConfig` / `validateCentral` mark the required fields (name, project, start, end; central also needs a project) with a red `*` and show the error on the field; the server enforces the same rules.
- Dates are always UTC, with the digits and month names of the chosen language. On the contest page the dates sit at the left edge and the countdown at the right edge of one line. `fitDateRow` measures it in three steps: the full countdown if it fits, else without its smallest unit, and if even that needs a second line both chips are left-aligned.
- Text size: the appearance panel (the **AA** button) sets `data-ps-size` (`s`/`l`/`xl`) on `<html>`, which changes the root font size (87.5 % / 112.5 % / 125 %). Every size in the template and stylesheet is in `rem`, so the whole interface scales; never add `px` font sizes. It is applied before first paint.
- The header and the phone Sync button are re-measured when a web font finishes loading (`document.fonts` `loadingdone`), because the Bangla fonts arrive after the first layout.
- "Proofread any page" opens its tab during the click and fills in the address when the server answers; a tab opened after the answer is blocked by most mobile browsers.
- Keyboard shortcuts use `event.code` (Alt+A accept, Alt+R reject, Alt+N next), so they work with Bangla/Avro layouts and never fire inside text fields.
- Cached contest/central data (localStorage) is shown instantly, then refreshed; links prefetch on hover; there is a top progress bar and fade transitions.
- Design system: ProofSource's **original colour theme** — the Wikisource-logo blues `ws.dark #294584`, `ws.chambray #375493`, `ws.cerulean #236798`, `ws.bright #006699`, `ws.nature #4D8AC0` on Tailwind slate, with emerald/amber/rose/sky for status — combined with Wikimedia **Codex** component conventions (2–4 px radii, 32 px controls, quiet/progressive buttons, underline tabs, system fonts, serif headings like the wikis). Progress bars show accepted (green) and pending (amber) pages. Shared classes: `.ps-card`, `.ps-row`, `.ps-stat`, `.ps-btn*` (Codex Button), `.ps-input`/`.ps-label` (Codex TextInput), `.ps-tabs`/`.ps-tab` (Codex Tabs), `.ps-chip`, `.ps-qbar`.
- Bangla typography: Bengali-script text uses **Hind Siliguri** (with the digits ০–৯ taken from **Noto Sans Bengali**, because Hind Siliguri draws ১ at letter height) and serif headings/big numbers use **Tiro Bangla**. All are self-hosted in `static/fonts/` (OFL), declared with `unicode-range` so they load only when Bangla is on screen; Latin text keeps the system fonts. See `static/fonts/README.md`.
- CSS build (only when the template or `static/src/app.css` changes): `npm install && npm run build:css`; commit `static/css/app.css`. Toolforge deploys need no Node.js.

---

## 8. Testing

- `python3 -m unittest discover -s tests` (more than 440 tests, network fully mocked; one of them parses the page's inline scripts with `node` and is skipped where node is missing): OAuth flow, counting rules, sync safety, review rules, equal distribution, bulk review, central contests, my-pages visibility, backup/restore/tamper, audit append-only, migration of an old database, deletion workflow, and `tests/test_security.py` (CSRF, headers/CSP, wiki allowlist, XSS, signed backups, exact tool-admin match, login expiry, token encryption + PKCE, ReDoS, rate limits, review locks). `tests/test_deep_review.py` covers the newest rules: an exclusion taken back, a page set back after the end, the number on the Review button, buttons the server would refuse and what only admins receive.
- The same suite runs against MariaDB: `PROOFSOURCE_TEST_DATABASE_URL='mysql+pymysql://user:pw@localhost/db?charset=utf8mb4' python3 -m unittest discover -s tests`.
- Load test (local, SQLite): 1k / 10k / 50k / 100k pages; 4 concurrent reviewers; restore of 50k pages ≈ 4 s.
- Browser tests were run with Playwright + Chromium: direct links, i18n, shortcuts, bulk selection, mobile (375 px) without horizontal overflow.

---

## 9. Deployment

### First time (per tool)

1. Create the ToolsDB database (as the tool, `become <tool>`):
   ```bash
   sql tools   # or: mariadb --defaults-file=~/replica.my.cnf -h tools.db.svc.wikimedia.cloud
   CREATE DATABASE `<user>__proofsource` CHARACTER SET utf8mb4 COLLATE utf8mb4_bin;
   ```
   (`<user>` is the `user` in `~/replica.my.cnf`, e.g. `s55555`. Never add the `_p` suffix: `_p` databases are public.)
2. Set the environment variables with `toolforge envvars create` (`OAUTH2_CLIENT_ID`, `OAUTH2_CLIENT_SECRET`, `SECRET_KEY`, `TOOLSDB_DATABASE=proofsource`).
3. Clone the repository into `~/www/python/src`:
   ```bash
   git clone <REPO_URL> ~/www/python/src
   cp ~/www/python/src/deploy/uwsgi.ini ~/www/python/uwsgi.ini
   ```
4. Inside `webservice python3.11 shell`, create the virtualenv and install dependencies:
   ```bash
   python3 -m venv ~/www/python/venv
   source ~/www/python/venv/bin/activate
   pip install -r ~/www/python/src/requirements.txt
   ```
5. Start the service with `toolforge webservice python3.11 start`. Tables are created automatically.
6. Recommended — keep contests synced without anyone having the page open:
   ```bash
   toolforge jobs run proofsource-sync --image python3.11 --schedule "*/15 * * * *" \
     --command "cd ~/www/python/src && ~/www/python/venv/bin/python manage.py sync"
   ```
7. Optional but recommended — snapshots independent of web traffic:
   ```bash
   toolforge jobs run proofsource-snapshot --image python3.11 --schedule "17 */12 * * *" \
     --command "cd ~/www/python/src && ~/www/python/venv/bin/python manage.py snapshot"
   ```

### Moving an existing SQLite installation to ToolsDB

SQLite lives on the NFS-mounted tool home, where file locking is unreliable with several uWSGI workers, and the file is readable by other tools unless its permissions are tightened. ToolsDB is the supported database on Toolforge.

```bash
# 1. create the database (step 1 above), then copy everything across:
cd ~/www/python/src && git pull
source ~/www/python/venv/bin/activate && pip install -r requirements.txt
TOOLSDB_DATABASE=proofsource python3 manage.py copy-db --from ~/www/python/src/instance/proofsource_v5.db
TOOLSDB_DATABASE=proofsource python3 manage.py check-db          # row counts per table
# 2. switch the web service over and restart it:
toolforge envvars create TOOLSDB_DATABASE proofsource
toolforge webservice restart
```
Users log in once more afterwards (OAuth logins are deliberately not copied). Rows whose parent no longer exists (SQLite never enforced foreign keys) are skipped and reported. Keep the old `.db` file as a backup.

### Update

```bash
cd ~/www/python/src && git pull && source ~/www/python/venv/bin/activate && pip install -r requirements.txt && toolforge webservice restart
```
The database migrates itself automatically on startup. **Always run the `pip install` step**: new versions may need new packages (this one adds `cryptography`).

### Troubleshooting

- **See the real error:** `toolforge webservice logs` (add `-f` to follow) shows the traceback behind any error page.
- **Login fails or the log says `The 'cryptography' package is not installed`:** the update was deployed without reinstalling the requirements. Run `source ~/www/python/venv/bin/activate && pip install -r ~/www/python/src/requirements.txt` inside `webservice python3.11 shell`, then `toolforge webservice restart`. Until then login still works, but tokens are stored unencrypted.
- **Login ends with "Login failed while talking to Wikimedia":** check `OAUTH2_CLIENT_ID`, `OAUTH2_CLIENT_SECRET` and that `OAUTH2_REDIRECT_URI` exactly matches the consumer's callback URL. As a last resort set `OAUTH2_USE_PKCE=0`.
- **"OAuth state mismatch":** the session cookie was lost between leaving and returning (another browser/tab, or `SECRET_KEY` changed between workers — set it with `toolforge envvars create SECRET_KEY …`).
- Page names on phones are fitted by `v-fit-title`: whole words up to the edge, the page number always. A user's pages use the contest header layout (`userCounts`).
- The review panel has two tabs: the queue and "reviewed by me" (`GET /api/contests/<id>/jury/reviewed`, own decisions, accepted/rejected). "Re-review" opens that page in the panel and returns to the list after the decision. A reviewer may always change their own earlier decision, even if the page is assigned to somebody else by now.
- In "reviewed by me" the reviewer can select several pages and give them the other verdict (`bulk/review` with `again: true`), even when bulk review (bulk re-review included) is off for the contest; only their own decisions are accepted that way.
