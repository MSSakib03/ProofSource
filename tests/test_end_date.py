"""Contest admins can move the end date either way; pages and points follow the dates. No network."""
from datetime import timedelta

from test_app import A, Base, db, Contest, ContestPage, utcnow  # noqa: F401 (sets up the path and mocks first)
from models import IndexBook  # noqa: E402


def _fmt(dt):
    return dt.strftime("%Y-%m-%dT%H:%M")


def dated_listing(pages):
    """A fake wiki: pages = {n: (user, proofread_time, rev)}. A page counts when it was proofread
    inside the window it is asked about, as the real history analysis decides."""
    def f(domain, base, start, end, known_revs=None, deadline=None):
        out = {}
        for n, (user, when, rev) in pages.items():
            if known_revs and known_revs.get(n) == rev:
                out[n] = {"page_number": n, "page_title": f"Page:{base}/{n}", "unchanged": True, "rev_latest": rev}
            elif start <= when <= end:
                out[n] = {"page_number": n, "page_title": f"Page:{base}/{n}", "level": 3, "eligible": True,
                          "proofreader": user, "validator": None, "rev_id": rev, "proofread_time": when,
                          "rev_latest": rev}
            else:
                out[n] = {"page_number": n, "page_title": f"Page:{base}/{n}", "level": 3, "eligible": False,
                          "reason": "first_proofread_outside_window", "rev_latest": rev}
        return out, True
    return f


class EndDateTests(Base):
    def setUp(self):
        super().setUp()
        self.now = utcnow().replace(second=0, microsecond=0)
        self.pages = {1: ("Alice", self.now - timedelta(days=4), 11),     # early in the contest
                      2: ("Bob", self.now - timedelta(days=1), 12)}       # late in the contest

    def contest(self, **extra):
        cid = self.make_contest(entries={})
        A.fetch_live_book_pages_from_wiki = dated_listing(self.pages)
        self.c.post(f"/api/contests/{cid}/sync", json={"force": True})
        return cid

    def set_end(self, cid, end):
        r = self.c.post(f"/api/contests/{cid}/config", json={"end_time": _fmt(end)}).json
        self.assertTrue(r["success"], r)
        self.c.post(f"/api/contests/{cid}/sync", json={"force": True})

    def accept(self, cid, n, bonus=0):
        with A.app.app_context():
            pid = ContestPage.query.filter_by(contest_id=cid, page_number=n).first().id
        r = self.c.post(f"/api/contests/{cid}/jury/submit", json={"page_id": pid, "decision": "accepted"})
        self.assertTrue(r.json.get("success"), r.json)
        if bonus:
            with A.app.app_context():
                db.session.get(ContestPage, pid).bonus_points = bonus
                db.session.commit()

    def page(self, cid, n):
        with A.app.app_context():
            p = ContestPage.query.filter_by(contest_id=cid, page_number=n).first()
            return p and {"status": p.review_status, "reason": p.revert_reason, "bonus": p.bonus_points,
                          "base": p.base_points}

    def points(self, cid):
        return {r["username"]: r["points"] for r in self.c.get(f"/api/contests/{cid}").json["leaderboard"]}

    def test_moving_the_end_earlier_stops_counting_later_pages(self):
        cid = self.contest()
        self.accept(cid, 1)
        self.accept(cid, 2)
        self.assertEqual(self.points(cid), {"Alice": 3, "Bob": 3})
        self.set_end(cid, self.now - timedelta(days=2))          # into the past, before Bob's page
        self.assertEqual(self.page(cid, 2)["status"], "reverted")
        self.assertEqual(self.page(cid, 2)["reason"], "outside_window")
        self.assertEqual(self.page(cid, 1)["status"], "accepted")
        self.assertEqual(self.points(cid).get("Alice"), 3)
        self.assertEqual(self.points(cid).get("Bob", 0), 0)

    def test_moving_it_back_restores_the_review_and_bonus(self):
        cid = self.contest()
        self.accept(cid, 2, bonus=2)
        end = self.now + timedelta(days=5)
        self.set_end(cid, self.now - timedelta(days=2))
        self.assertEqual(self.points(cid).get("Bob", 0), 0)
        self.set_end(cid, end)
        p = self.page(cid, 2)
        self.assertEqual((p["status"], p["reason"], p["bonus"]), ("accepted", None, 2))
        self.assertEqual(self.points(cid)["Bob"], 5)
        with A.app.app_context():
            self.assertTrue(A.AuditLog.query.filter_by(contest_id=cid, action="page_restored", new_value="accepted").count())

    def test_extending_an_ended_contest_counts_the_pages_after_the_old_end(self):
        late = self.now - timedelta(hours=6)
        self.pages[3] = ("Carol", late, 13)
        cid = self.contest()
        self.set_end(cid, self.now - timedelta(days=2))          # it "ended" two days ago
        self.assertEqual(self.page(cid, 3)["reason"], "outside_window")   # Carol's page was after that end
        self.set_end(cid, self.now + timedelta(days=1))          # extended again
        self.assertEqual(self.page(cid, 3)["status"], "pending_review")
        self.set_end(cid, self.now - timedelta(hours=1))         # ended an hour ago: still counts
        self.assertEqual(self.page(cid, 3)["status"], "pending_review")

    def test_a_book_own_end_never_reaches_past_the_contest_end(self):
        cid = self.contest()
        with A.app.app_context():
            b = IndexBook.query.filter_by(contest_id=cid).first()
            b.end_time = self.now + timedelta(days=5)            # the book's own end, inside the old window
            db.session.commit()
        self.set_end(cid, self.now - timedelta(days=2))
        self.assertEqual(self.page(cid, 2)["status"], "reverted")
        with A.app.app_context():
            b = IndexBook.query.filter_by(contest_id=cid).first()
            c = db.session.get(Contest, cid)
            self.assertEqual(b.window(c)[1], c.end_time)

    def test_a_proofread_after_the_change_is_judged_by_the_new_end(self):
        cid = self.contest()
        self.set_end(cid, self.now - timedelta(days=2))
        # a new page proofread after the (new) end never enters the contest
        self.pages[4] = ("Dan", self.now - timedelta(hours=1), 14)
        A.fetch_live_book_pages_from_wiki = dated_listing(self.pages)
        self.c.post(f"/api/contests/{cid}/sync", json={"force": True})
        self.assertIsNone(self.page(cid, 4))

    def test_closed_contest_end_stays_until_it_is_reopened(self):
        cid = self.contest()
        self.assertTrue(self.c.post(f"/api/contests/{cid}/close", json={"closed": True}).json["success"])
        with A.app.app_context():
            end = db.session.get(Contest, cid).end_time
        self.c.post(f"/api/contests/{cid}/config", json={"end_time": _fmt(self.now - timedelta(days=2))})
        with A.app.app_context():
            self.assertEqual(db.session.get(Contest, cid).end_time, end)
