"""Single-book syncs respect the contest's sync lock; closing stops a running sync; failed wiki edits are reported."""
import os
from datetime import timedelta

from test_app import A, Base, db, Contest, utcnow  # noqa: F401 (sets up the path and mocks first)
from unittest import mock  # noqa: E402
from models import IndexBook  # noqa: E402


class SingleBookSyncLock(Base):
    def _title(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1)})
        with A.app.app_context():
            return cid, IndexBook.query.filter_by(contest_id=cid).first().title

    def test_adding_a_book_waits_when_a_sync_is_running(self):
        cid, title = self._title()
        with A.app.app_context():
            db.session.get(Contest, cid).sync_started_at = utcnow()
            db.session.commit()
        with mock.patch.object(A, "sync_book_with_wikisource") as sync:
            r = self.c.post(f"/api/contests/{cid}/books", json={"title": "Index:Another.pdf", "points": 3})
            self.assertTrue(r.json.get("success"), r.json)
            sync.assert_not_called()           # the running sync (or the next) picks the new book up
        with A.app.app_context():              # the other worker's lock is left alone
            self.assertIsNotNone(db.session.get(Contest, cid).sync_started_at)

    def test_adding_a_book_syncs_and_frees_the_lock_when_idle(self):
        cid, _ = self._title()
        with mock.patch.object(A, "sync_book_with_wikisource") as sync:
            r = self.c.post(f"/api/contests/{cid}/books", json={"title": "Index:Another.pdf", "points": 3})
            self.assertTrue(r.json.get("success"), r.json)
            sync.assert_called_once()
        with A.app.app_context():
            self.assertIsNone(db.session.get(Contest, cid).sync_started_at)

    def test_a_stale_lock_does_not_block_forever(self):
        cid, _ = self._title()
        with A.app.app_context():
            db.session.get(Contest, cid).sync_started_at = utcnow() - timedelta(seconds=A.SYNC_LOCK_SECONDS + 5)
            db.session.commit()
        with mock.patch.object(A, "sync_book_with_wikisource") as sync:
            self.c.post(f"/api/contests/{cid}/books", json={"title": "Index:Another.pdf", "points": 3})
            sync.assert_called_once()


class ClosingStopsASync(Base):
    def test_a_sync_stops_between_books_once_the_contest_is_closed(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1)})
        with A.app.app_context():
            db.session.add(IndexBook(contest_id=cid, title="Index:Second.pdf", base_name="Second.pdf", total_pages=5, is_active=True))
            db.session.commit()
        calls = []

        def fake(contest, book, full=False, deadline=None):
            calls.append(book.title)
            Contest.query.filter_by(id=contest.id).update({"closed_at": utcnow()})   # an admin closes it meanwhile
            db.session.commit()
            return True

        with A.app.app_context():
            c = db.session.get(Contest, cid)
            with mock.patch.object(A, "sync_book_with_wikisource", side_effect=fake), \
                    mock.patch.object(A, "sync_user_renames"), mock.patch.object(A, "assign_pending"):
                A.sync_contest_books(c)
        self.assertEqual(len(calls), 1, calls)


class FailedWikiEditsAreShown(Base):
    def test_the_review_screen_warns_for_a_failed_or_skipped_wiki_edit(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        tpl = open(os.path.join(root, "templates", "index.html"), encoding="utf-8").read()
        self.assertIn("rejectedWikiNotice", tpl)
        self.assertIn("wikiSkippedNotice", tpl)
        for lang in ("en", "bn"):
            txt = open(os.path.join(root, "translations", lang + ".json"), encoding="utf-8").read()
            self.assertIn('"rejectedWikiNotice"', txt)
            self.assertIn('"wikiSkippedNotice"', txt)


if __name__ == "__main__":
    import unittest
    unittest.main()


class SemiClosedWithoutReview(Base):
    """A contest without review is semi-closed once its time is over: only its admins can still sync it."""

    def _ended(self, review):
        cid = self.make_contest(review=review, entries={1: ("Alice", 3, 1)})
        with A.app.app_context():
            c = db.session.get(Contest, cid)
            c.end_time = utcnow() - timedelta(hours=2)
            c.last_synced_at = None
            db.session.commit()
        return cid

    def test_others_cannot_sync_after_the_end_and_see_no_sync_button(self):
        cid = self._ended(review=False)
        self.login("Rev")                                     # not a contest admin
        with mock.patch.object(A, "sync_contest_books") as sync:
            r = self.c.post(f"/api/contests/{cid}/sync", json={"force": True})
            self.assertEqual(r.json.get("reason"), "admin_only")
            sync.assert_not_called()
        c = self.c.get(f"/api/contests/{cid}").json["contest"]
        self.assertFalse(c["can_sync"])
        self.assertFalse(c["needs_sync"])

    def test_the_contest_admin_can_still_sync(self):
        cid = self._ended(review=False)
        self.login("Admin")
        with mock.patch.object(A, "sync_contest_books", return_value={"complete": True}) as sync:
            self.c.post(f"/api/contests/{cid}/sync", json={"force": True})
            sync.assert_called_once()
        self.assertTrue(self.c.get(f"/api/contests/{cid}").json["contest"]["can_sync"])

    def test_a_contest_with_review_keeps_syncing_for_everyone(self):
        cid = self._ended(review=True)
        self.login("Rev")
        self.assertTrue(self.c.get(f"/api/contests/{cid}").json["contest"]["can_sync"])

    def test_the_template_hides_the_button_when_sync_is_not_allowed(self):
        html = open(os.path.join(os.path.dirname(__file__), "..", "templates", "index.html"), encoding="utf-8").read()
        self.assertIn("active.contest.can_sync !== false", html)
        self.assertIn("data-sync-top", html)
        self.assertNotIn("data-sync-beside", html)
