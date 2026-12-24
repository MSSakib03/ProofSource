"""Renamed accounts keep one identity (the new name) everywhere, plus the remaining reliability fixes. No network."""
from datetime import timedelta

from test_app import A, Base, db, Contest, ContestPage, live, utcnow  # noqa: F401 (sets up the path and mocks first)
import backup_engine  # noqa: E402
import manage  # noqa: E402
from models import Enrollment, Hub, IndexBook, UserRename  # noqa: E402

WIKI = "bn.wikisource.org"


def page_by_number(cid, n):
    return ContestPage.query.filter_by(contest_id=cid, page_number=n).first()


def eligible_entry(n, user, rev_id, rev_latest=None, level=3):
    """One listing entry as fetch_live_book_pages_from_wiki returns it for a changed page."""
    return {"page_number": n, "page_title": f"Page:Book.pdf/{n}", "level": level, "eligible": True,
            "proofreader": user, "validator": None, "rev_id": rev_id, "proofread_time": utcnow() - timedelta(days=1),
            "rev_latest": rev_latest or rev_id}


class RenameBase(Base):
    def setUp(self):
        super().setUp()
        self._orig = (A.fetch_user_renames, A.user_exists)
        A.fetch_user_renames = lambda domain, since, **k: ([], True, since)
        A.user_exists = lambda domain, names: {}

    def tearDown(self):
        A.fetch_user_renames, A.user_exists = self._orig
        A.invalidate_tool_admin_cache()

    def rename_log(self, *pairs):
        """The wiki's rename log contains these renames; read it now."""
        when = utcnow()
        A.fetch_user_renames = lambda domain, since, **k: (
            [{"old": o, "new": n, "time": when, "log_id": i + 1} for i, (o, n) in enumerate(pairs)], True, when)
        with A.app.app_context():
            A.sync_user_renames(WIKI, force=True)

    def accept(self, cid, n):
        with A.app.app_context():
            pid = page_by_number(cid, n).id
        r = self.c.post(f"/api/contests/{cid}/jury/submit", json={"page_id": pid, "decision": "accepted"})
        self.assertTrue(r.json.get("success"), r.json)

    def board(self, cid):
        return {r["username"]: r for r in self.c.get(f"/api/contests/{cid}").json["leaderboard"]}


class RenameLogTests(RenameBase):
    def test_every_stored_name_moves_to_the_new_name(self):
        cid = self.make_contest(entries={1: ("Old", 3, 1), 2: ("Alice", 3, 2)},
                                juries="Admin, Old", admins="Old", excluded_users="")
        self.accept(cid, 1)
        self.rename_log(("Old", "New"))
        with A.app.app_context():
            c = db.session.get(Contest, cid)
            self.assertIn("New", A.split_users(c.juries))
            self.assertNotIn("Old", A.split_users(c.juries))
            self.assertIn("New", A.split_users(c.admins))
            self.assertNotIn("Old", A.split_users(c.admins))
            p = page_by_number(cid, 1)
            self.assertEqual((p.proofreader, p.review_status), ("New", "accepted"))
            self.assertEqual(A.AuditLog.query.filter_by(contest_id=cid, action="user_renamed").count(), 1)
        b = self.board(cid)
        self.assertIn("New", b)
        self.assertNotIn("Old", b)
        self.assertEqual(b["New"]["accepted"], 1)

    def test_new_edits_under_the_new_name_keep_the_review(self):
        cid = self.make_contest(entries={1: ("Old", 3, 1)})
        self.accept(cid, 1)
        self.rename_log(("Old", "New"))
        # the page is edited again (new revision), the history now says "New" for everything
        A.fetch_live_book_pages_from_wiki = live({1: ("New", 3, 7)})
        self.c.post(f"/api/contests/{cid}/sync", json={"force": True})
        with A.app.app_context():
            p = page_by_number(cid, 1)
            self.assertEqual((p.proofreader, p.review_status), ("New", "accepted"))
            self.assertEqual(A.AuditLog.query.filter_by(contest_id=cid, action="credit_moved").count(), 0)
        self.assertEqual(list(self.board(cid)), ["New"])

    def test_a_chain_of_renames_ends_at_the_last_name(self):
        cid = self.make_contest(entries={1: ("A1", 3, 1)})
        self.rename_log(("A1", "B2"), ("B2", "C3"))
        with A.app.app_context():
            self.assertEqual(page_by_number(cid, 1).proofreader, "C3")
            self.assertEqual(A.renamed_name(WIKI, "A1"), "C3")

    def test_pages_of_someone_who_took_the_old_name_later_stay_theirs(self):
        cid = self.make_contest(entries={1: ("Old", 3, 1)})
        when = utcnow() - timedelta(days=3)
        with A.app.app_context():
            p = page_by_number(cid, 1)
            p.proofread_time = utcnow()          # proofread after the rename: a new account called "Old"
            db.session.commit()
        A.fetch_user_renames = lambda domain, since, **k: ([{"old": "Old", "new": "New", "time": when, "log_id": 9}], True, when)
        with A.app.app_context():
            A.sync_user_renames(WIKI, force=True)
            self.assertEqual(page_by_number(cid, 1).proofreader, "Old")

    def test_the_log_is_read_once(self):
        cid = self.make_contest(entries={1: ("Old", 3, 1)})
        self.rename_log(("Old", "New"))
        self.rename_log(("Old", "New"))           # same log entry read again (boundary): applied once
        with A.app.app_context():
            self.assertEqual(UserRename.query.count(), 1)
            self.assertEqual(A.AuditLog.query.filter_by(contest_id=cid, action="user_renamed").count(), 1)

    def test_closed_and_ended_contests_take_the_new_name_too(self):
        cid = self.make_contest(entries={1: ("Old", 3, 1)})
        self.assertTrue(self.c.post(f"/api/contests/{cid}/close", json={"closed": True}).json["success"])
        self.rename_log(("Old", "New"))
        with A.app.app_context():
            self.assertEqual(page_by_number(cid, 1).proofreader, "New")

    def test_old_user_links_open_the_new_name(self):
        cid = self.make_contest(entries={1: ("Old", 3, 1)})
        self.rename_log(("Old", "New"))
        r = self.c.get(f"/api/contests/{cid}/user/Old/pages").json
        self.assertEqual(r["username"], "New")
        self.assertEqual(r["total"], 1)

    def test_reviewer_renamed_keeps_reviewing_under_the_new_name(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1), 2: ("Alice", 3, 2)}, juries="Admin, Rev",
                                review_assignment="equal")
        A.fetch_live_book_pages_from_wiki = live({1: ("Alice", 3, 1), 2: ("Alice", 3, 2)})
        self.c.post(f"/api/contests/{cid}/sync", json={"force": True})
        self.rename_log(("Rev", "Reviewer New"))
        rev = self.login("Reviewer New", A.app.test_client())
        r = rev.get(f"/api/contests/{cid}/jury/next-page?scope=mine").json
        self.assertTrue(r["has_page"], r)
        self.assertEqual(r["my_stats"]["assigned_pending"], 1)

    def test_root_tool_admin_keeps_rights_after_a_logged_rename(self):
        self.make_contest(entries={})
        self.assertFalse(A.is_super_admin("MS Sakib Renamed"))
        self.rename_log(("MS Sakib", "MS Sakib Renamed"))
        A.invalidate_tool_admin_cache()
        with A.app.app_context():
            self.assertTrue(A.is_super_admin("MS Sakib Renamed"))


class SubmissionModeRenameTests(RenameBase):
    def test_enrolled_under_the_old_name_counts_for_the_new_name(self):
        cid = self.make_contest(entries={}, submission_mode="enroll")
        old = self.login("Old", A.app.test_client())
        self.assertTrue(old.post(f"/api/contests/{cid}/enroll").json["success"])
        self.rename_log(("Old", "New"))
        with A.app.app_context():
            self.assertEqual([e.username for e in Enrollment.query.filter_by(contest_id=cid)], ["New"])
        A.fetch_live_book_pages_from_wiki = live({1: ("New", 3, 1)})
        self.c.post(f"/api/contests/{cid}/sync", json={"force": True})
        with A.app.app_context():
            self.assertEqual(page_by_number(cid, 1).review_status, "pending_review")   # listed automatically

    def test_enrolled_under_both_names_keeps_one_enrolment(self):
        cid = self.make_contest(entries={}, submission_mode="enroll")
        for name in ("Old", "New"):
            self.assertTrue(self.login(name, A.app.test_client()).post(f"/api/contests/{cid}/enroll").json["success"])
        self.rename_log(("Old", "New"))
        with A.app.app_context():
            self.assertEqual([e.username for e in Enrollment.query.filter_by(contest_id=cid)], ["New"])

    def test_manual_mode_pages_of_the_old_name_can_be_submitted_by_the_new_name(self):
        cid = self.make_contest(entries={1: ("Old", 3, 1)}, submission_mode="manual")
        with A.app.app_context():
            self.assertEqual(page_by_number(cid, 1).review_status, "eligible")
        self.rename_log(("Old", "New"))
        new = self.login("New", A.app.test_client())
        pages = new.get(f"/api/contests/{cid}/my-eligible").json["pages"]
        self.assertEqual(len(pages), 1)
        r = new.post(f"/api/contests/{cid}/submit", json={"page_ids": [pages[0]["id"]]}).json
        self.assertTrue(r["success"], r)
        with A.app.app_context():
            self.assertEqual(page_by_number(cid, 1).review_status, "pending_review")


class RevisionRenameTests(RenameBase):
    """No rename log yet (e.g. it could not be read): the same revision under another name."""

    def _listing(self, entry):
        def f(domain, base, start, end, known_revs=None, deadline=None):
            return {entry["page_number"]: dict(entry)}, True
        return f

    def test_same_revision_new_name_is_a_rename_not_a_takeover(self):
        cid = self.make_contest(entries={1: ("Old", 3, 1), 2: ("Old", 3, 2)}, juries="Admin, Rev")
        self.accept(cid, 1)
        A.user_exists = lambda domain, names: {n: False for n in names}     # "Old" no longer exists
        A.fetch_live_book_pages_from_wiki = self._listing(eligible_entry(1, "New", rev_id=1, rev_latest=5))
        self.c.post(f"/api/contests/{cid}/sync", json={"force": True})
        with A.app.app_context():
            p1, p2 = page_by_number(cid, 1), page_by_number(cid, 2)
            self.assertEqual((p1.proofreader, p1.review_status), ("New", "accepted"))
            self.assertEqual(p2.proofreader, "New")          # the person's other pages follow
            self.assertEqual(UserRename.query.one().source, "revision")
            self.assertEqual(A.AuditLog.query.filter_by(contest_id=cid, action="credit_moved").count(), 0)

    def test_old_account_still_there_is_not_a_rename(self):
        cid = self.make_contest(entries={1: ("Old", 3, 1)})
        A.user_exists = lambda domain, names: {n: True for n in names}
        A.fetch_live_book_pages_from_wiki = self._listing(eligible_entry(1, "New", rev_id=1, rev_latest=5))
        self.c.post(f"/api/contests/{cid}/sync", json={"force": True})
        with A.app.app_context():
            self.assertEqual(UserRename.query.count(), 0)

    def test_inferred_rename_never_gives_tool_admin_rights(self):
        cid = self.make_contest(entries={1: ("MS Sakib", 3, 1)})
        A.user_exists = lambda domain, names: {n: False for n in names}
        A.fetch_live_book_pages_from_wiki = self._listing(eligible_entry(1, "Someone Else", rev_id=1, rev_latest=5))
        self.c.post(f"/api/contests/{cid}/sync", json={"force": True})
        A.invalidate_tool_admin_cache()
        with A.app.app_context():
            self.assertEqual(page_by_number(cid, 1).proofreader, "Someone Else")
            self.assertFalse(A.is_super_admin("Someone Else"))


class RemainingFixTests(RenameBase):
    def test_unknown_bots_leave_pages_for_the_next_sync(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1)})
        orig = A.identify_bot_users

        def failing(domain, users, strict=False):
            if strict:
                raise A.BotCheckFailed(domain)
            return set()
        A.identify_bot_users = failing
        try:
            A.fetch_live_book_pages_from_wiki = live({1: ("Alice", 3, 1), 2: ("SomeBot", 3, 2)})
            self.c.post(f"/api/contests/{cid}/sync", json={"force": True})
        finally:
            A.identify_bot_users = orig
        with A.app.app_context():
            self.assertIsNone(page_by_number(cid, 2))       # not listed, and read again next time
        A.fetch_live_book_pages_from_wiki = live({1: ("Alice", 3, 1), 2: ("SomeBot", 3, 2)})
        self.c.post(f"/api/contests/{cid}/sync", json={"force": True})
        self.assertEqual(list(self.board(cid)), ["Alice"])

    def test_pages_that_earn_nothing_are_not_read_again(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1)})
        calls = []

        def f(domain, base, start, end, known_revs=None, deadline=None):
            calls.append(dict(known_revs or {}))
            out = {1: {"page_number": 1, "page_title": "Page:Book.pdf/1", "unchanged": True, "rev_latest": 1}}
            if (known_revs or {}).get(5) == 50:
                out[5] = {"page_number": 5, "page_title": "Page:Book.pdf/5", "unchanged": True, "rev_latest": 50}
            else:
                out[5] = {"page_number": 5, "page_title": "Page:Book.pdf/5", "level": 3, "eligible": False,
                          "rev_latest": 50}
            return out, True
        A.fetch_live_book_pages_from_wiki = f
        self.c.post(f"/api/contests/{cid}/sync", json={"force": True})
        self.c.post(f"/api/contests/{cid}/sync", json={"force": True})
        self.assertEqual(calls[-1].get(5), 50)
        # a rule change makes every page count again
        self.c.post(f"/api/contests/{cid}/config", json={"excluded_users": "Somebody"})
        with A.app.app_context():
            self.assertIsNone(IndexBook.query.filter_by(contest_id=cid).first().skipped_revs)

    def test_review_decision_during_a_sync_is_not_overwritten(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1)})
        with A.app.app_context():
            p = page_by_number(cid, 1)
            p.review_status = "needs_fix"
            db.session.commit()
            pid = p.id
        base = live({1: ("Alice", 3, 2)})

        def slow_listing(*a, **k):
            # a reviewer accepts the page while the wiki is being read
            with A.app.app_context():
                p = db.session.get(ContestPage, pid)
                p.review_status, p.reviewed_at = "accepted", utcnow()
                db.session.commit()
            return base(*a, **k)
        A.fetch_live_book_pages_from_wiki = slow_listing
        self.c.post(f"/api/contests/{cid}/sync", json={"force": True})
        with A.app.app_context():
            self.assertEqual(db.session.get(ContestPage, pid).review_status, "accepted")

    def test_central_bonus_policy_no_clears_given_bonus(self):
        cid = self._central_child()
        with A.app.app_context():
            p = page_by_number(cid, 1)
            p.bonus_points = 2
            db.session.commit()
        self.assertTrue(self.c.post("/api/central/hub1/config", json={"bonus_policy": "no"}).json["success"])
        with A.app.app_context():
            self.assertEqual(page_by_number(cid, 1).bonus_points, 0)

    def test_central_end_can_move_into_the_past_and_reaches_the_projects(self):
        cid = self._central_child()
        past = (utcnow() - timedelta(hours=1)).replace(second=0, microsecond=0)
        r = self.c.post("/api/central/hub1/config", json={"end_time": past.strftime("%Y-%m-%dT%H:%M")}).json
        self.assertTrue(r["success"], r)
        with A.app.app_context():
            self.assertEqual(db.session.get(Contest, cid).end_time, past)

    def _central_child(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1)})
        with A.app.app_context():
            now = utcnow()
            h = Hub(slug="hub1", title="Hub", created_by="Admin", admins="Admin", approval_status="approved",
                    start_time=now - timedelta(days=5), end_time=now + timedelta(days=5), proofread_points=3)
            db.session.add(h)
            db.session.flush()
            db.session.get(Contest, cid).hub_id = h.id
            db.session.commit()
        return cid

    def test_restore_follows_the_central_rules_again(self):
        cid = self._central_child()
        backup = self.c.get(f"/api/contests/{cid}/backup.json").get_data(as_text=True)
        with A.app.app_context():
            h = Hub.query.filter_by(slug="hub1").first()
            h.proofread_points = 9
            A.apply_central_rules(db.session.get(Contest, cid))
            db.session.commit()
        from io import BytesIO
        r = self.c.post(f"/api/contests/{cid}/restore",
                        data={"file": (BytesIO(backup.encode()), "b.json")}, content_type="multipart/form-data")
        self.assertTrue(r.json.get("success"), r.json)
        with A.app.app_context():
            self.assertEqual(db.session.get(Contest, cid).proofread_points, 9)

    def test_backup_with_bad_shapes_is_refused_not_crashing(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1)})
        import json
        payload = json.loads(self.c.get(f"/api/contests/{cid}/backup.json").get_data(as_text=True))
        payload["counts"] = "x"
        payload["data"]["books"][0]["_id"] = [1]
        errs = backup_engine.validate_backup(payload, cid, allow_unsigned=True)
        self.assertTrue(errs)

    def test_rescan_never_breaks_a_running_sync(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1)})
        with A.app.app_context():
            c = db.session.get(Contest, cid)
            c.sync_started_at = utcnow()
            db.session.commit()
        self.assertEqual(manage.cmd_rescan([cid]), 1)
        with A.app.app_context():
            self.assertIsNotNone(page_by_number(cid, 1).last_rev_id)


class RenameLogReaderTests(Base):
    def test_reads_every_page_of_the_log_in_both_formats(self):
        import wiki_engine
        from datetime import datetime
        from unittest import mock
        answers = [
            {"query": {"logevents": [
                {"logid": 1, "title": "User:Old one", "timestamp": "2026-03-01T10:00:00Z",
                 "params": {"olduser": "Old one", "newuser": "New_one", "edits": 4}},
                {"logid": 2, "title": "User:Hidden", "timestamp": "2026-03-02T10:00:00Z", "actionhidden": True}]},
             "continue": {"lecontinue": "x", "continue": "-||"}},
            {"query": {"logevents": [
                {"logid": 3, "title": "User:Legacy", "timestamp": "2026-03-03T10:00:00Z",
                 "params": {"4::olduser": "Legacy", "5::newuser": "Legacy2"}}]}},
        ]
        seen = []

        class R:
            def __init__(s, js): s._js = js
            def json(s): return s._js

        def get(url, params=None, **k):
            seen.append(dict(params))
            return R(answers[len(seen) - 1])
        with mock.patch.object(wiki_engine.requests, "get", get):
            out, complete, last = wiki_engine.fetch_user_renames("bn.wikisource.org", datetime(2026, 1, 1))
        self.assertTrue(complete)
        self.assertEqual([(r["old"], r["new"], r["log_id"]) for r in out],
                         [("Old one", "New one", 1), ("Legacy", "Legacy2", 3)])
        self.assertEqual(last, datetime(2026, 3, 3, 10))
        self.assertEqual(seen[1].get("lecontinue"), "x")
        self.assertEqual(seen[0]["letype"], "renameuser")

    def test_a_failed_read_is_incomplete(self):
        import wiki_engine
        from datetime import datetime
        out, complete, last = wiki_engine.fetch_user_renames("bn.wikisource.org", datetime(2026, 1, 1))
        self.assertEqual((out, complete, last), ([], False, datetime(2026, 1, 1)))
