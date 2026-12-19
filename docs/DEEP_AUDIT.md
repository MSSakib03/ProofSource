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
| Wiki | `Page:Book.pdf/²` (or Bangla digits) crashed or collided with a real page | ASCII-only page numbers |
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

## Found, not fixed yet

- Wiki edits carry no `baserevid`, so a reviewer's stale text can overwrite a newer fix.
- `canonical_username` does no Unicode (NFC) or bidi-mark normalisation.
- Book add/update runs a sync without the sync lock; closing a contest does not stop a running sync.
- Restore can move a started contest's start date and does not export `notified_at`.
- New central children are approved by the approval of any one wiki's admin.
- `batch-revert` repeats the same 50 failing pages; `in_app_validate` reports success when the wiki edit failed.
- Public central/leaderboard endpoints are uncached; `GET next-page` takes a lock.
- `migrate_schema` string defaults, 100-character username columns, `maybe_auto_snapshot` inside a request.
- Accessibility: dialog focus trap, tab/menu ARIA, form label association, tap-target size, light-mode contrast.
- Unsaved-form guard on navigation (logo, header links).
