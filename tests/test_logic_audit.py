"""Regression tests for the logic audit of the review and sync rules. No network."""
from datetime import timedelta

from test_app import A, Base, db, Contest, ContestPage, utcnow  # noqa: F401 (sets up the path and mocks first)
from models import IndexBook  # noqa: E402


def live(rev, latest=None, user="Alice", when=-timedelta(days=1)):
    def f(domain, base, start, end, known_revs=None, deadline=None):
        return {1: {"page_number": 1, "page_title": f"Page:{base}/1", "level": 3, "eligible": True,
                    "proofreader": user, "validator": None, "rev_id": rev,
                    "proofread_time": utcnow() + when, "rev_latest": latest or rev,
                    "latest_time": utcnow() + timedelta(minutes=5) if latest else utcnow() - timedelta(days=1)}}, True
    return f


class CorrectedPagesReturnToReview(Base):
    def _reviewed(self, decision):
        cid = self.make_contest()
        A.fetch_live_book_pages_from_wiki = live(11)
        self.c.post(f"/api/contests/{cid}/sync", json={"force": True})
        with A.app.app_context():
            pid = ContestPage.query.filter_by(contest_id=cid, page_number=1).first().id
        r = self.c.post(f"/api/contests/{cid}/jury/submit", json={"page_id": pid, "decision": decision})
        self.assertTrue(r.json.get("success"), r.json)
        return cid, pid

    def _status(self, pid):
        with A.app.app_context():
            return db.session.get(ContestPage, pid).review_status

    def test_a_correction_that_keeps_the_page_proofread_goes_back_to_the_reviewers(self):
        # the usual fix: the text is edited, the page stays at Proofread, so the proofread revision is the same
        cid, pid = self._reviewed("needs_fix")
        A.fetch_live_book_pages_from_wiki = live(11, latest=12)
        self.c.post(f"/api/contests/{cid}/sync", json={"force": True})
        self.assertEqual(self._status(pid), "pending_review")

    def test_an_untouched_page_keeps_needs_fix(self):
        cid, pid = self._reviewed("needs_fix")
        with A.app.app_context():
            A.forget_page_revs(contest_id=cid)
            db.session.commit()
        self.c.post(f"/api/contests/{cid}/sync", json={"force": True})
        self.assertEqual(self._status(pid), "needs_fix")

    def test_a_rejected_page_proofread_anew_is_reviewed_again_and_an_untouched_one_is_not(self):
        cid, pid = self._reviewed("rejected")
        with A.app.app_context():
            A.forget_page_revs(contest_id=cid)
            db.session.commit()
        self.c.post(f"/api/contests/{cid}/sync", json={"force": True})
        self.assertEqual(self._status(pid), "rejected")
        A.fetch_live_book_pages_from_wiki = live(15, when=timedelta(minutes=5))
        self.c.post(f"/api/contests/{cid}/sync", json={"force": True})
        self.assertEqual(self._status(pid), "pending_review")


class SmallRules(Base):
    def test_removing_a_book_with_kept_points_keeps_validation_only_rows(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1)})
        with A.app.app_context():
            b = IndexBook.query.filter_by(contest_id=cid).first()
            bid = b.id
            db.session.add(ContestPage(contest_id=cid, book_id=bid, page_number=2, page_title="Page:x/2", wiki_level=4,
                                       review_status="unproofread", validator="Vera", base_points=0, bonus_points=0))
            db.session.add(ContestPage(contest_id=cid, book_id=bid, page_number=3, page_title="Page:x/3", wiki_level=3,
                                       review_status="eligible", proofreader="Bob", base_points=0, bonus_points=0))
            db.session.commit()
        r = self.c.post(f"/api/contests/{cid}/books/{bid}/remove", json={"mode": "keep_points"})
        self.assertTrue(r.json["success"], r.json)
        with A.app.app_context():
            left = {p.page_number for p in ContestPage.query.filter_by(contest_id=cid)}
        self.assertIn(2, left)
        self.assertNotIn(3, left)

    def test_reviewer_typed_with_an_underscore_is_one_person(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1)})
        with A.app.app_context():
            c = db.session.get(Contest, cid)
            c.juries = "some_reviewer, Other"
            c.review_assignment = "equal"
            p = ContestPage.query.filter_by(contest_id=cid).first()
            p.review_status, p.reviewed_by = "accepted", "Some reviewer"
            db.session.commit()
            names = [r["username"] for r in A.compute_jury_statistics(c)]
            self.assertEqual(sorted(names), ["Other", "Some reviewer"])
            for n in (2, 3):
                db.session.add(ContestPage(contest_id=cid, book_id=p.book_id, page_number=n, page_title=f"Page:x/{n}",
                                           wiki_level=3, review_status="pending_review", proofreader="Bob",
                                           assigned_to="Some reviewer", base_points=3, bonus_points=0))
            db.session.commit()
            self.assertEqual(A.assign_pending(c)["assigned"], 0)      # their pages are theirs, not handed out again

    def test_same_address_twice_is_refused_not_an_error(self):
        body = {"title": "Central", "slug": "twice", "start_time": "2030-01-01T00:00", "end_time": "2030-02-01T00:00",
                "projects": [{"wiki_domain": "bn.wikisource.org"}]}
        r1 = self.c.post("/api/central", json=body)
        r2 = self.c.post("/api/central", json=body)
        if r1.json.get("success"):
            self.assertEqual(r2.json.get("error_code"), "slug_taken", r2.json)


if __name__ == "__main__":
    import unittest
    unittest.main()
