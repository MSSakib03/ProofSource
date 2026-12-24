"""Defects found by the sixth round of the audit."""
import os
import sys
import unittest
from datetime import timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_app import A  # noqa: E402
from test_audit_round2 import Round2  # noqa: E402
from test_wiki_edit_safety import FakeWiki, edit  # noqa: E402
from models import Contest, ContestPage, db, utcnow  # noqa: E402


class SetBackPageTests(Round2):
    def test_a_page_set_back_on_the_wiki_is_never_raised_by_accepting_it(self):
        for rights in ((), ("pagequality-admin",)):
            fake = FakeWiki(revid=5, level=1, text="unfinished", rights=rights)
            r = edit(fake, base_revid=5)
            self.assertEqual((r["saved_on_wiki"], r["not_proofread"], fake.posts), (False, True, []))
        self.assertTrue(edit(FakeWiki(revid=5, level=4, text="x"), level=1, base_revid=5)["saved_on_wiki"])     # rejecting still works

    def test_the_decision_is_refused_and_the_sync_reads_the_page(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1), 2: ("Alice", 3, 2)}, jury_mode="in_app_validate", bulk=True)
        A.edit_wikisource_live = lambda **k: {"saved_on_wiki": False, "skipped": True, "not_proofread": True,
                                              "current_level": 1, "error": "x"}
        pid = self.pid(cid)
        self.assertEqual(self.decide(cid, pid)["error_code"], "page_not_reviewable")
        self.assertEqual(self.cols(pid, "review_status", "reviewed_by"), ("pending_review", None))
        with A.app.app_context():       # accepted earlier: it stops counting at once
            db.session.get(ContestPage, pid).review_status = "accepted"
            db.session.commit()
        self.assertEqual(self.decide(cid, pid)["error_code"], "page_not_reviewable")
        self.assertEqual(self.cols(pid, "review_status", "wiki_level"), ("reverted", 1))
        self.assertEqual(self.board(cid).get("Alice"), 0)
        r = self.c.post(f"/api/contests/{cid}/bulk/review", json={"decision": "accepted", "page_ids": [self.pid(cid, 2)]}).json
        self.assertEqual((r["done"], r["failed"][0]["error_code"]), ([], "page_not_reviewable"))


class ProofreadAnewTests(Round2):
    def again(self, decision, when):
        """Alice's page is reviewed; the next sync finds a new proofread revision of hers, made at `when`."""
        cid = self.make_contest(entries={1: ("Alice", 3, 1)}, max_bonus_points=2)
        pid = self.pid(cid)
        self.decide(cid, pid, decision)

        def read(*a, **k):
            return {1: {"page_number": 1, "page_title": "Page:Book.pdf/1", "level": 3, "eligible": True, "proofreader": "Alice",
                        "rev_id": 9, "rev_latest": 9, "proofread_time": utcnow() + when, "latest_time": utcnow() + when}}, True
        A.fetch_live_book_pages_from_wiki = read
        with A.app.app_context():
            for _ in range(2):
                A.sync_contest_books(db.session.get(Contest, cid))
        return self.cols(pid, "review_status", "proofread_rev_id")

    def test_work_done_after_the_review_is_reviewed_again(self):
        for decision in ("accepted", "rejected", "needs_fix"):
            self.assertEqual(self.again(decision, timedelta(minutes=5)), ("pending_review", 9))

    def test_a_review_of_the_new_work_stands(self):
        for decision in ("accepted", "rejected", "needs_fix"):
            self.assertEqual(self.again(decision, -timedelta(hours=1)), (decision, 9))


if __name__ == "__main__":
    unittest.main()
