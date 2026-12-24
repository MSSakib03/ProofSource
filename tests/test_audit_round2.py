"""Defects found by the second round of the audit."""
import os
import sys
import unittest
from datetime import timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_app import A, Base, live  # noqa: E402
from models import AuditLog, Contest, ContestPage, IndexBook, db, utcnow  # noqa: E402
import wiki_engine as W  # noqa: E402

FMT = "%Y-%m-%dT%H:%M"


class Round2(Base):
    def setUp(self):
        super().setUp()
        for name in ("edit_wikisource_live", "fetch_live_book_pages_from_wiki"):
            p = mock.patch.object(A, name, getattr(A, name))
            p.start()
            self.addCleanup(p.stop)

    def board(self, cid):
        return {r["username"]: r["points"] for r in self.c.get(f"/api/contests/{cid}").json["leaderboard"]}

    def pid(self, cid, n=1):
        with A.app.app_context():
            return ContestPage.query.filter_by(contest_id=cid, page_number=n).one().id

    def cols(self, pid, *names):
        with A.app.app_context():
            p = db.session.get(ContestPage, pid)
            return tuple(getattr(p, n) for n in names)

    def set_pages(self, **values):
        with A.app.app_context():
            ContestPage.query.update(values)
            db.session.commit()

    def decide(self, cid, pid, decision="accepted", who="Rev"):
        self.login(who)
        return self.c.post(f"/api/contests/{cid}/jury/submit", json={"page_id": pid, "decision": decision, "body": "x"}).json

    def closes(self, cid, at_call):
        """A wiki edit during which (the at_call-th time) the contest is closed."""
        real, n = A.edit_wikisource_live, [0]

        def edit(**k):
            n[0] += 1
            if n[0] == at_call:
                with A.app.app_context():
                    Contest.query.filter_by(id=cid).update({"closed_at": utcnow(), "closed_by": "Admin"})
                    db.session.commit()
            return real(**k)
        return edit


class PointsTests(Round2):
    def test_a_book_under_another_spelling_is_the_same_book(self):
        cid = self.make_contest(review=False, books="Index:Foo bar.pdf", entries={1: ("Alice", 3, 11)})
        self.login("Admin")
        for title in ("Index:Foo_bar.pdf", "Index:foo bar.pdf"):
            self.assertEqual(self.c.post(f"/api/contests/{cid}/books", json={"title": title}).json["error_code"], "book_exists")
        with A.app.app_context():
            IndexBook.query.update({"base_name": "Foo_bar.pdf"})        # as older versions stored it
            db.session.commit()
        self.assertEqual(self.c.post(f"/api/contests/{cid}/books", json={"title": "Index:Foo bar.pdf"}).json["error_code"], "book_exists")

    def test_review_work_never_turns_into_validation_points(self):
        for change in ({"juries": "Admin"}, {"end": True}):
            cid = self.make_contest(entries={1: ("Alice", 3, 1)}, validate_points=2, jury_mode="in_app_validate")
            self.decide(cid, self.pid(cid))
            self.assertEqual(self.board(cid), {"Alice": 3})
            self.login("Admin")
            if "juries" in change:
                self.c.post(f"/api/contests/{cid}/config", json=change)
            else:
                with A.app.app_context():       # the dates move away and back: the validator goes and returns
                    p = ContestPage.query.filter_by(contest_id=cid).one()
                    A._set_validator(p, None)
                    A._set_validator(p, "Rev")
                    db.session.commit()
            self.assertEqual(self.board(cid), {"Alice": 3})

    def test_a_reopening_does_not_change_how_the_first_validation_was_made(self):
        p = ContestPage(wiki_level=4, validator="Rev", reviewed_by="Rev", validated_in_tool=True)
        p.wiki_level = 3
        A._set_validator(p, None)
        p.wiki_level = 4
        A._set_validator(p, "Rev")          # the page history names the first validator again
        self.assertTrue(p.validated_in_tool)

    def test_accepting_again_leaves_the_first_validation_alone(self):
        for first, in_tool in (("Rev", True), ("Val", False), ("Rev2", False)):
            cid = self.make_contest(entries={1: ("Alice", 3, 1)}, jury_mode="in_app_validate", validate_points=1, juries="Rev, Rev2")
            pid = self.pid(cid)
            with A.app.app_context():
                p = db.session.get(ContestPage, pid)
                p.validator, p.validated_in_tool, p.tool_validator = first, in_tool, first if in_tool else None
                db.session.commit()
            real = A.edit_wikisource_live
            A.edit_wikisource_live = lambda **k: {"saved_on_wiki": True, "raised": True, "level": 4, "user": "Rev2", "revid": 9}
            try:
                self.login("Rev2")
                self.assertTrue(self.c.post(f"/api/contests/{cid}/jury/submit", json={"page_id": pid, "decision": "accepted"}).json["success"])
            finally:
                A.edit_wikisource_live = real
            self.assertEqual(self.cols(pid, "validator", "validated_in_tool"), (first, in_tool))

    def test_old_rows_keep_how_the_page_was_validated(self):
        for first, before, in_tool in (("Rev", "Rev", True), ("Rev2", None, False)):       # (validator, reviewer so far)
            cid = self.make_contest(entries={1: ("Alice", 3, 1)}, validate_points=1, juries="Rev, Rev2")
            pid = self.pid(cid)
            for decision in ("accepted", "needs_fix", "pending_review"):
                with A.app.app_context():
                    p = db.session.get(ContestPage, pid)
                    p.validator, p.reviewed_by, p.wiki_level, p.validated_in_tool = first, before, 4, None
                    p.review_status = "accepted" if before else "pending_review"
                    db.session.commit()
                self.login("Rev2")
                self.c.post(f"/api/contests/{cid}/jury/submit", json={"page_id": pid, "decision": decision})
                if before or decision != "pending_review":
                    self.assertEqual(self.cols(pid, "validator", "validated_in_tool"), (first, in_tool), decision)
        p = ContestPage(wiki_level=4, validator="Rev", reviewed_by="Rev")
        A._list_page(p, 3)
        self.assertTrue(p.validated_in_tool)

    def test_validations_of_people_who_did_not_enrol(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1)}, submission_mode="enroll", validate_points=2)
        self.set_pages(validator="Val", wiki_level=4, validated_in_tool=False)
        r = self.c.get(f"/api/contests/{cid}/user/Val/pages").json
        self.assertEqual((r["pages"], r["summary"]["points"]), ([], 0))

    def test_a_book_added_again_keeps_its_excluded_pages(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1)})
        with A.app.app_context():
            b = IndexBook.query.filter_by(contest_id=cid).one()
            b.excluded_pages, b.total_pages, bid, title = "1-3, 60", 50, b.id, b.title
            db.session.commit()
        self.login("Admin")
        self.c.post(f"/api/contests/{cid}/books/{bid}/remove", json={"mode": "keep_points"})
        r = self.c.post(f"/api/contests/{cid}/books", json={"title": title, "excluded_pages": ""}).json       # as the form sends it
        self.assertTrue(r["success"], r)
        with A.app.app_context():
            self.assertEqual(db.session.get(IndexBook, bid).excluded_pages, "1-3, 60")

    def test_a_removed_book_leaves_nothing_to_submit(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1)}, submission_mode="manual", validate_points=1)
        self.set_pages(validator="Val", wiki_level=4)
        with A.app.app_context():
            bid = IndexBook.query.filter_by(contest_id=cid).one().id
        self.login("Admin")
        self.c.post(f"/api/contests/{cid}/books/{bid}/remove", json={"mode": "keep_points"})
        self.login("Alice")
        self.assertEqual(self.c.get(f"/api/contests/{cid}/my-eligible").json["pages"], [])
        self.assertEqual(self.cols(self.pid(cid), "review_status", "validator"), ("unproofread", "Val"))


class ReviewTests(Round2):
    def test_the_same_decision_again_retries_a_failed_wiki_edit(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1), 2: ("Alice", 3, 2)}, jury_mode="in_app_validate", bulk=True)
        real, pid = A.edit_wikisource_live, self.pid(cid)
        A.edit_wikisource_live = lambda **k: {"saved_on_wiki": False, "error": "expired"}
        self.decide(cid, pid)
        self.decide(cid, self.pid(cid, 2))
        A.edit_wikisource_live = real
        self.assertTrue(self.decide(cid, pid)["wiki_result"]["saved_on_wiki"])
        r = self.c.post(f"/api/contests/{cid}/bulk/review", json={"decision": "accepted", "page_ids": [self.pid(cid, 2)]}).json
        self.assertEqual((len(r["done"]), r["unchanged"]), (1, []))
        self.assertTrue(self.decide(cid, pid)["duplicate"])

    def test_nothing_is_decided_once_the_contest_is_closed(self):
        cid = self.make_contest(entries={i: ("Alice", 3, i) for i in range(1, 5)}, jury_mode="in_app_validate", bulk=True)
        ids = [self.pid(cid, i) for i in range(1, 5)]
        A.edit_wikisource_live = self.closes(cid, 2)
        self.login("Rev")
        r = self.c.post(f"/api/contests/{cid}/bulk/review", json={"decision": "accepted", "page_ids": ids}).json
        self.assertEqual((r["done"], {f["error_code"] for f in r["failed"]}), (ids[:1], {"contest_closed"}))

    def test_batch_revert_leaves_pages_accepted_meanwhile(self):
        cid = self.make_contest(entries={i: ("Alice", 3, i) for i in range(1, 4)})
        ids, done = [self.pid(cid, i) for i in range(1, 4)], []
        self.set_pages(review_status="rejected")

        def edit(**k):
            done.append(k["page_title"])
            if len(done) == 1:
                with A.app.app_context():
                    ContestPage.query.filter_by(id=ids[2]).update({"review_status": "accepted"})
                    db.session.commit()
            return {"saved_on_wiki": True, "revid": 99}
        A.edit_wikisource_live = edit
        self.login("Admin")
        self.c.post(f"/api/contests/{cid}/batch-revert", json={})
        self.assertEqual(len(done), 2)
        self.assertEqual(self.cols(ids[2], "review_status", "wiki_level"), ("accepted", 3))

    def test_a_rejected_page_set_back_on_the_wiki_stays_rejected(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1)}, reject_action="instant_revert")
        pid = self.pid(cid)
        self.decide(cid, pid, "rejected")
        self.login("Admin")
        self.c.post(f"/api/contests/{cid}/config", json={"end_time": (utcnow() + timedelta(days=9)).strftime(FMT)})
        A.fetch_live_book_pages_from_wiki = live({1: ("Alice", 1, 999)})
        self.c.post(f"/api/contests/{cid}/sync", json={"force": True})
        self.assertEqual(self.cols(pid, "review_status", "wiki_level"), ("rejected", 1))

    def test_a_renamed_person_cannot_decide_their_own_dispute(self):
        cid = self.make_contest(entries={1: ("OldName", 3, 1)})
        pid, t = self.pid(cid), (utcnow() - timedelta(days=1)).isoformat()
        self.set_pages(review_status=A.HELD, credit_dispute=A.json.dumps(
            {"key": "1|2", "first": {"user": "OldName", "rev": 1, "time": t}, "second": {"user": "Bob", "rev": 2, "time": t}}))
        with A.app.app_context():
            A.record_user_rename("bn.wikisource.org", "OldName", "Rev", utcnow(), 1)
            db.session.commit()
        self.login("Rev")
        r = self.c.post(f"/api/contests/{cid}/pages/{pid}/credit-decision", json={"choice": "first"})
        self.assertEqual(r.json["error_code"], "own_page_review")


class SyncTests(Round2):
    def test_a_book_removed_or_added_while_another_is_read(self):
        cid = self.make_contest(books="Index:Book.pdf\nIndex:Two.pdf", entries={})
        seen = []

        def read(domain, base, *a, **k):
            seen.append(base)
            if len(seen) == 1:
                import threading

                def change():
                    with A.app.app_context():
                        db.session.delete(IndexBook.query.filter_by(contest_id=cid, base_name=base).one())
                        db.session.add(IndexBook(contest_id=cid, title="Index:New.pdf", base_name="New.pdf"))
                        db.session.commit()
                th = threading.Thread(target=change)
                th.start()
                th.join()
            return {}, True
        A.fetch_live_book_pages_from_wiki = read
        with A.app.app_context():
            A.sync_contest_books(db.session.get(Contest, cid))
            self.assertIsNone(db.session.get(Contest, cid).last_synced_at)      # New.pdf still has to be read
        self.assertEqual(len(seen), 2)

    def test_an_empty_history_is_an_error(self):
        now = utcnow()
        with mock.patch.object(W, "iter_revision_history", lambda *a: iter(())):
            self.assertTrue(W.verify_page_in_contest_window("x", "y", now, now).get("error"))

    def test_the_trash_sweep_is_nobodys_action(self):
        self.make_contest()
        with A.app.app_context():
            Contest.query.update({"deleted_at": utcnow() - timedelta(days=8)})
            db.session.commit()
        self.login("Visitor")
        with A.app.test_request_context():
            A.purge_expired_trash(force=True)
        with A.app.app_context():
            self.assertEqual({a.username for a in AuditLog.query.filter_by(action="contest_purged")}, {"system"})


class CentralTests(Round2):
    def make(self):
        self.login("Sysop")
        n = utcnow()
        self.P = [{"wiki_domain": f"{x}.wikisource.org", "admins": "X"} for x in ("bn", "hi", "ta")]
        r = self.c.post("/api/central", json={"title": "H", "slug": "h", "start_time": (n + timedelta(days=2)).strftime(FMT),
                                              "end_time": (n + timedelta(days=9)).strftime(FMT), "projects": self.P[:1]})
        self.assertTrue(r.json["success"], r.json)

    def projects(self):
        with A.app.app_context():
            return {c.wiki_domain[:2]: c.admins for c in Contest.query.all()}

    def test_a_project_added_by_somebody_else_stays(self):
        self.make()
        self.c.post("/api/central/h/config", json={"projects": self.P[:2]})
        self.c.post("/api/central/h/config", json={"projects": [self.P[0], self.P[2]], "projects_base": self.P[:1]})
        self.assertEqual(set(self.projects()), {"bn", "hi", "ta"})
        self.c.post("/api/central/h/config", json={"projects": [{**self.P[0], "admins": "Y"}], "projects_base": self.P[:2]})
        self.assertEqual(self.projects(), {"bn": "Y", "ta": "X"})

    def test_a_decision_reaches_the_projects_logs_and_can_be_undone(self):
        self.make()
        self.c.post("/api/central/h/approve", json={"decision": "rejected"})
        with A.app.app_context():
            self.assertEqual(AuditLog.query.filter(AuditLog.contest_id.isnot(None), AuditLog.action == "contest_approval").count(), 1)
            for m in (A.Hub, Contest):
                m.query.update({"created_by": "Z", "admins": "Z"})
            db.session.commit()
        self.assertEqual(self.c.get("/api/central/h").status_code, 200)
        self.login("Alice")
        self.assertEqual(self.c.get("/api/central/h").status_code, 404)


if __name__ == "__main__":
    unittest.main()
