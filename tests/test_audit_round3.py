"""Defects found by the third round of the audit."""
import os
import sys
import unittest
from datetime import timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_app import A  # noqa: E402
from test_audit_round2 import Round2  # noqa: E402
from models import AuditLog, Contest, ContestPage, IndexBook, db, utcnow  # noqa: E402


class ValidationCreditTests(Round2):
    def test_a_corrected_text_leaves_the_validation_with_its_owner(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1)}, validate_points=2, jury_mode="in_app_validate")
        self.set_pages(wiki_level=4, validator="Val", validated_in_tool=False)
        A.edit_wikisource_live = lambda **k: {"saved_on_wiki": True, "revid": 9, "user": "Val", "level": 4, "raised": False}
        self.decide(cid, self.pid(cid))
        self.assertEqual(self.board(cid), {"Alice": 3, "Val": 2})

    def test_an_unread_validation_is_left_to_the_next_sync(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1)}, validate_points=2, jury_mode="in_app_validate")
        pid = self.pid(cid)
        before = self.cols(pid, "last_rev_id")
        A.edit_wikisource_live = lambda **k: {"saved_on_wiki": True, "revid": 9, "user": "Val", "level": 4, "raised": False}
        self.decide(cid, pid)
        self.assertEqual(self.cols(pid, "validator", "last_rev_id"), (None,) + before)

    def test_a_second_reviewer_does_not_turn_review_work_into_points(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1)}, validate_points=2, jury_mode="in_app_validate", juries="Rev, Rev2")
        pid = self.pid(cid)
        self.decide(cid, pid)
        self.set_pages(reviewed_by="Rev2")
        with A.app.app_context():
            p = db.session.get(ContestPage, pid)
            A._set_validator(p, None)
            A._set_validator(p, "Rev")
            db.session.commit()
        self.assertEqual(self.board(cid), {"Alice": 3})


class MeanwhileTests(Round2):
    def test_a_correction_is_seen_after_the_dates_moved_away_and_back(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 7)})
        pid, now = self.pid(cid), utcnow()
        self.set_pages(review_status="reverted", reverted_from="needs_fix", revert_reason=A.OUTSIDE_WINDOW,
                       proofread_rev_id=7, reviewed_at=now - timedelta(hours=2))
        lp = {"page_number": 1, "page_title": "Page:Book.pdf/1", "level": 3, "eligible": True, "proofreader": "Alice",
              "validator": None, "rev_id": 7, "rev_latest": 8, "proofread_time": now - timedelta(hours=5), "latest_time": now}
        A.fetch_live_book_pages_from_wiki = lambda *a, **k: ({1: lp}, True)
        with A.app.app_context():
            A.sync_contest_books(db.session.get(Contest, cid), full=True)
        self.assertEqual(self.cols(pid, "review_status"), ("pending_review",))

    def test_no_book_is_added_to_a_contest_closed_meanwhile(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1)})
        self.login("Admin")

        def count(*a):
            with A.app.app_context():
                Contest.query.filter_by(id=cid).update({"closed_at": utcnow()})
                db.session.commit()
            return 5
        with mock.patch.object(A, "fetch_index_page_count", count):
            r = self.c.post(f"/api/contests/{cid}/books", json={"title": "Index:New.pdf"})
        self.assertEqual((r.status_code, r.json["error_code"]), (409, "contest_closed"))
        with A.app.app_context():
            self.assertEqual(IndexBook.query.filter_by(contest_id=cid).count(), 1)

    def test_a_page_removed_during_its_wiki_edit(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1), 2: ("Alice", 3, 2)}, jury_mode="in_app_validate")
        ids = [self.pid(cid, 1), self.pid(cid, 2)]

        def edit(**k):
            with A.app.app_context():
                ContestPage.query.filter_by(page_title=k["page_title"]).delete()
                db.session.commit()
            return {"saved_on_wiki": True, "revid": 9}
        A.edit_wikisource_live = edit
        self.assertEqual(self.decide(cid, ids[0])["error_code"], "page_not_reviewable")
        with A.app.app_context():
            self.assertIn('"stored": false', AuditLog.query.filter_by(action="review_decision").one().details)
        self.set_pages(review_status="rejected")
        self.login("Admin")
        self.assertEqual(self.c.post(f"/api/contests/{cid}/batch-revert", json={}).status_code, 200)


class CreditTests(Round2):
    def test_a_disputed_page_cannot_go_to_a_bot(self):
        cid = self.make_contest(entries={1: ("Ann", 3, 1)})
        pid = self.pid(cid)
        self.set_pages(review_status=A.HELD, credit_dispute=A.json.dumps(
            {"key": "1|2", "first": {"user": "Ann", "rev": 1, "time": None}, "second": {"user": "Zbot", "rev": 2, "time": None}}))
        self.login("Rev")
        with mock.patch.object(A, "identify_bot_users", lambda d, names, **k: {n.lower() for n in names if n == "Zbot"}):
            for choice, code in (("second", "cannot_earn"), ("first", None)):
                r = self.c.post(f"/api/contests/{cid}/pages/{pid}/credit-decision", json={"choice": choice})
                self.assertEqual(r.json.get("error_code"), code)

    def test_a_page_set_back_on_the_wiki_can_only_be_rejected(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1)})
        self.set_pages(review_status="rejected", wiki_level=1)
        for decision in ("accepted", "needs_fix", "pending_review"):
            self.assertEqual(self.decide(cid, self.pid(cid), decision)["error_code"], "page_not_reviewable")

    def test_other_reviewers_have_every_page_read_again(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1)})
        self.login("Admin")
        self.c.post(f"/api/contests/{cid}/config", json={"juries": "Rev, New"})
        self.assertEqual(self.cols(self.pid(cid), "last_rev_id"), (None,))

    def test_a_page_validated_here_is_read_once_more(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1)}, jury_mode="in_app_validate")
        pid = self.pid(cid)
        before = self.cols(pid, "last_rev_id")
        self.decide(cid, pid)
        self.assertEqual(self.cols(pid, "last_rev_id", "wiki_level"), before + (4,))


if __name__ == "__main__":
    unittest.main()
