# Deep audit (December 2026)

Five reviewers read `app.py`, `wiki_engine.py`, `models.py`, `backup_engine.py`, `security.py`,
`manage.py` and `templates/index.html`. Each finding was checked in the code before it was
fixed. Every fix has a test in `tests/test_audit_fixes.py`.

## Fixed

| Area | Problem | Fix |
|---|---|---|
| Startup | The secret-key fallback logged through `log` before it was defined (NameError) | Logger defined first |
| Access | Admin/jury/creator lists compared with plain `lower()`, so `Foo_Bar` never matched the login `Foo Bar` | Canonical name matching everywhere |
| Renames | A failed account check was treated as "old account is gone" | A rename is inferred only on a definite "missing" answer |
| Review | A reviewer's "needs fix" was reset to pending after any re-read of the same revision (e.g. every rules change) | Reset only when the proofreader saved a new revision |
| Books | `remove` with an unknown `mode` deleted the book and all its pages | Only `keep_points` / `delete_all` are accepted |
| Books | Updating a book failed after the contest end moved earlier | Dates the book already has are not re-judged |
| Books | Re-adding a removed book kept the old points on its pages | Pages are recalculated |
| Wiki | `Page:Book.pdf/²` crashed or collided with a real page | Only decimal digits, of any one script (`পাতা:Book.pdf/১২` is page 12: bn, hi, mr, as and fa number their pages that way) |
| Wiki | Moved indexes left `#REDIRECT` pages that counted as unproofread pages | `gapfilterredir=nonredirects` |
| Wiki | A hidden-user edit took its author from text anyone can write | Author stays "Unknown" |
| Security | Non-ASCII `X-CSRF-Token` / backup signature gave a 500 | Compared as bytes |
| Privacy | Deletion reasons and rejected contests were public | Admins only / 404 for others |
| Input | `"false"` counted as true; `books` of the wrong type gave a 500; a bad date in a central contest showed the raw text | `as_bool`, `_text_value`, `invalid_dates` |
| Approval | Any value other than "approved" rejected a contest | Only `approved` / `rejected` |
| Bonus | Lowering the bonus ceiling left higher bonuses in place | Clamped |
| Bulk review | The note of the page open in the workspace was written to every selected page | Pages keep their own note |
| UI | Saving a book after a background refresh cleared its own dates | Dates are sent only when the editor holds them |
| UI | Awaiting-decision times were 6 hours early in UTC+6 | Zone-less times are read as UTC |
| UI | Ten audit actions showed raw `act_…` keys and could not be filtered | Texts (en, bn), filter entries, readable fallback |
| UI | Sticky header scrolled away; low contrast "show more" links in dark mode | `overflow-x: clip`; dark variants |
| UI | A stale CSRF token after a login in another tab lost the user's work | One automatic retry with the new token |
| UI | Another contest's empty Awaiting/Reverted tab; red borders left from another form | Reset on open |

## Also fixed afterwards

| Area | Problem | Fix |
|---|---|---|
| Wiki edits | A reviewer's older copy could silently overwrite a page edited after it was opened | The reviewer's revision is sent along; if the wiki moved on, the page is validated as it is now (and the reviewer is told). The edit is sent with `baserevid`, so a simultaneous edit is a conflict, not an overwrite |
| Batch revert | The same 50 failing pages were picked again and again; a page validated meanwhile was blindly lowered | 10 pages per request with a cursor; the level is checked before writing |
| Names | No MediaWiki-style normalisation | NFC (ড়/ঢ়/য় become base letter + nukta, as the wiki stores them), direction marks and odd spaces removed |
| Start date | Locked once the contest began | Can be moved after accepting a warning (contests and central contests) |
| Accessibility | No dialog focus, unnamed fields, missing toggle states, small tap targets, low contrast | See `tests/test_accessibility.py` |
| Navigation | Header links dropped an unsaved form | Confirmation, and a warning when closing the tab |
| Restore | An older backup moved a started contest's start date back; `notified_at` was not exported | A started contest keeps its start (`start_kept` in the result); notice state is part of the backup |
| Sync | Book add/update synced without the sync lock; closing a contest did not stop a running sync | The single-book sync takes the same lock (and waits for the running sync if there is one); a sync stops between books once the contest is closed |
| Review | A failed or skipped wiki edit on reject (instant revert) or accept showed a plain success | The reviewer is told that the wiki edit failed, or that the wiki page had changed and was left alone |
| UI design | See `docs/UI_AUDIT.md` | One recipe per component; consistent status colours |

## Found, not fixed yet

- Public central/leaderboard endpoints are uncached; `GET next-page` takes a lock.
- `migrate_schema` string defaults, 100-character username columns, `maybe_auto_snapshot` inside a request.
