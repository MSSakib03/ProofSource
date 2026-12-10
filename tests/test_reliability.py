"""Regression tests for sync/review reliability fixes. No network."""
import os
import time
from datetime import datetime, timedelta

from test_app import A, Base, db, Contest, ContestPage, live  # noqa: F401 (sets up the path and mocks first)
import backup_engine  # noqa: E402
import wiki_engine  # noqa: E402


def _rev(revid, user, level, text, ts, **extra):
    body = f'<noinclude><pagequality level="{level}" user="{user}" /></noinclude>{text}<noinclude></noinclude>'
    rev = {"revid": revid, "user": user, "timestamp": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
           "slots": {"main": {"*": body}}}
    rev.update(extra)
    return rev


class ExclusionLiftTests(Base):
    def test_lifting_a_user_exclusion_brings_the_pages_back(self):
        entries = {1: ("Alice", 3, 11), 2: ("Bob", 3, 12)}
        cid = self.make_contest(entries=entries, excluded_users="Bob")
        self.assertEqual(self.c.get(f"/api/contests/{cid}").json["stats"]["listed_pages"], 1)
        A.fetch_live_book_pages_from_wiki = f = live(entries)
        self.assertTrue(self.c.post(f"/api/contests/{cid}/config", json={"excluded_users": ""}).json["success"])
        self.c.post(f"/api/contests/{cid}/sync", json={"force": True})
        self.assertEqual(f.calls[-1]["known"], {})            # every page is checked again
        self.assertEqual(self.c.get(f"/api/contests/{cid}").json["stats"]["listed_pages"], 2)

    def test_excluded_user_matches_with_underscores(self):
        cid = self.make_contest(entries={1: ("Some User", 3, 1), 2: ("Alice", 3, 2)}, excluded_users="Some_User")
        names = [r["username"] for r in self.c.get(f"/api/contests/{cid}").json["leaderboard"]]
        self.assertEqual(names, ["Alice"])

    def test_lifting_a_page_exclusion_brings_the_page_back(self):
        entries = {1: ("Alice", 3, 11), 2: ("Bob", 3, 12)}
        cid = self.make_contest(entries=entries)
        with A.app.app_context():
            bid = ContestPage.query.filter_by(contest_id=cid).first().book_id
        A.fetch_live_book_pages_from_wiki = live(entries)
        self.c.post(f"/api/contests/{cid}/books/{bid}/update", json={"excluded_pages": "2"})
        self.assertEqual(self.c.get(f"/api/contests/{cid}").json["stats"]["listed_pages"], 1)
        A.fetch_live_book_pages_from_wiki = f = live(entries)
        self.c.post(f"/api/contests/{cid}/books/{bid}/update", json={"excluded_pages": ""})
        self.assertEqual(f.calls[-1]["known"], {})
        self.assertEqual(self.c.get(f"/api/contests/{cid}").json["stats"]["listed_pages"], 2)


class ListingSafetyTests(Base):
    def test_an_empty_listing_never_reverts_a_whole_book(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 11), 2: ("Bob", 3, 12)})
        A.fetch_live_book_pages_from_wiki = live({}, complete=True)
        self.c.post(f"/api/contests/{cid}/sync", json={"force": True})
        self.assertEqual(self.c.get(f"/api/contests/{cid}").json["stats"]["listed_pages"], 2)

    def test_unknown_namespace_reads_nothing_and_is_incomplete(self):
        wiki_engine.NS_CACHE.pop("xx.wikisource.org", None)
        out, complete = wiki_engine.fetch_live_book_pages_from_wiki(
            "xx.wikisource.org", "Book.pdf", datetime(2026, 1, 1), datetime(2026, 2, 1))
        self.assertEqual((out, complete), ({}, False))

    def test_en_dash_ranges_are_excluded_at_sync_too(self):
        self.assertEqual(wiki_engine.parse_excluded_pages_spec("2–4, 7"), {2, 3, 4, 7})


class HistoryTests(Base):
    S, E = datetime(2026, 1, 1), datetime(2026, 1, 31, 23, 59)

    def test_hidden_text_is_not_a_text_change(self):
        revs = [_rev(1, "Alice", 1, "text by Alice", datetime(2026, 1, 2)),
                {"revid": 2, "user": "X", "timestamp": "2026-01-03T00:00:00Z", "slots": {"main": {"texthidden": ""}}},
                _rev(3, "Bob", 3, "text by Alice", datetime(2026, 1, 4))]
        out = wiki_engine.analyze_page_history(revs, self.S, self.E)
        self.assertFalse(out["eligible"])          # Bob only changed the status

    def test_end_minute_is_inclusive(self):
        revs = [_rev(1, "Alice", 1, "a", datetime(2026, 1, 2)),
                _rev(2, "Bob", 3, "b", datetime(2026, 1, 31, 23, 59, 30))]
        out = wiki_engine.analyze_page_history(revs, self.S, self.E)
        self.assertTrue(out["eligible"])
        self.assertEqual(out["proofreader"], "Bob")


class ReviewTests(Base):
    def test_equal_assignment_ignores_name_case(self):
        cid = self.make_contest(entries={n: ("Alice", 3, n) for n in range(1, 7)},
                                juries="admin, Rev", review_assignment="equal")
        A.fetch_live_book_pages_from_wiki = live({n: ("Alice", 3, n) for n in range(1, 7)})
        self.c.post(f"/api/contests/{cid}/sync", json={"force": True})       # pages are shared out on sync
        with A.app.app_context():
            self.assertEqual({p.assigned_to for p in ContestPage.query.filter_by(contest_id=cid)}, {"Admin", "Rev"})
        r = self.c.get(f"/api/contests/{cid}/jury/next-page?scope=mine").json
        self.assertTrue(r["has_page"])
        self.assertGreater(r["my_stats"]["assigned_pending"], 0)

    def test_bulk_review_respects_another_reviewers_lock(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1), 2: ("Alice", 3, 2)}, bulk=True)
        with A.app.app_context():
            pages = ContestPage.query.filter_by(contest_id=cid).order_by(ContestPage.page_number).all()
            pages[0].locked_by_jury, pages[0].jury_lock_expires = "Rev", A.utcnow() + timedelta(minutes=5)
            db.session.commit()
            ids = [p.id for p in pages]
        r = self.c.post(f"/api/contests/{cid}/bulk/review",
                        json={"decision": "accepted", "page_ids": ids, "touch_wiki": False}).json
        self.assertEqual(r["done"], [ids[1]])
        self.assertEqual([f["error_code"] for f in r["failed"]], ["page_locked"])

    def test_lock_route_refuses_a_live_lock_of_someone_else(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1)})
        with A.app.app_context():
            p = ContestPage.query.filter_by(contest_id=cid).first()
            p.locked_by_jury, p.jury_lock_expires = "Rev", A.utcnow() + timedelta(minutes=5)
            db.session.commit()
            pid = p.id
        r = self.c.post(f"/api/contests/{cid}/jury/lock", json={"page_id": pid})
        self.assertEqual(r.status_code, 409)


class SnapshotLockTests(Base):
    def test_a_stale_lock_does_not_stop_snapshots(self):
        d = backup_engine.backup_dir()
        os.makedirs(d, exist_ok=True)
        lock = os.path.join(d, ".snapshot.lock")
        with open(lock, "w"):
            pass
        old = time.time() - 3600
        os.utime(lock, (old, old))
        for f in os.listdir(d):
            if f.startswith("db-"):
                os.remove(os.path.join(d, f))
        backup_engine._last_check[0] = 0
        called = []
        orig = backup_engine.snapshot_database
        backup_engine.snapshot_database = lambda engine, kind: called.append(kind)
        try:
            backup_engine.maybe_auto_snapshot(None)
        finally:
            backup_engine.snapshot_database = orig
        self.assertEqual(called, ["auto"])
        self.assertFalse(os.path.exists(lock))
