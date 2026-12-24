"""Pages someone reopened and proofread again themself are held for the admins' decision, and
pages decided by older rules are checked again when the rules change. No network."""
import json
from datetime import timedelta

from test_app import A, Base, db, Contest, ContestPage, utcnow  # noqa: F401 (sets up the path and mocks first)
import wiki_engine as W  # noqa: E402


def claim(user, when, rev, opened_by=None, reopened_by=None, in_window=True, changed=True):
    return {"proofreader": user, "proofread_time": when.isoformat(), "rev_id": rev, "in_window": in_window,
            "content_changed": changed, "reopened_by": reopened_by, "opened_by": opened_by}


class ResolveTests(Base):
    def setUp(self):
        super().setUp()
        self.t = utcnow() - timedelta(days=2)

    def test_someone_reopens_another_page_and_proofreads_it_again(self):
        r = W.resolve_claims([claim("A", self.t, 1, reopened_by="B"),
                              claim("B", self.t + timedelta(hours=1), 2, opened_by="B")], 3)
        self.assertTrue(r["needs_decision"])
        self.assertEqual((r["dispute"]["first"]["user"], r["dispute"]["second"]["user"]), ("A", "B"))
        self.assertEqual(r["proofreader"], "A")

    def test_reopening_your_own_page_needs_no_decision(self):
        r = W.resolve_claims([claim("A", self.t, 1, reopened_by="A"),
                              claim("A", self.t + timedelta(hours=1), 2, opened_by="A")], 3)
        self.assertFalse(r.get("needs_decision"))
        self.assertEqual(r["proofreader"], "A")

    def test_no_earlier_claim_in_the_contest_earns_nothing_as_before(self):
        # e.g. ভোগ/১: proofread before the contest, reopened and re-marked by the same person
        r = W.resolve_claims([claim("B", self.t, 2, opened_by="B")], 3)
        self.assertFalse(r["eligible"])
        self.assertFalse(r.get("needs_decision"))

    def test_proofread_again_after_the_end_stays_with_the_earlier_proofreader(self):
        r = W.resolve_claims([claim("A", self.t, 1, reopened_by="B"),
                              claim("B", self.t + timedelta(days=9), 2, opened_by="B", in_window=False)], 3)
        self.assertFalse(r.get("needs_decision"))
        self.assertEqual((r["proofreader"], r["credit_note"]), ("A", "self_reclaimed"))

    def test_someone_else_after_the_self_reopening_wins_as_usual(self):
        r = W.resolve_claims([claim("A", self.t, 1, reopened_by="B"),
                              claim("B", self.t + timedelta(hours=1), 2, opened_by="B", reopened_by="C"),
                              claim("C", self.t + timedelta(hours=2), 3, opened_by="C")], 3)
        self.assertTrue(r["needs_decision"])            # C reopened it and proofread it again: still a case
        r = W.resolve_claims([claim("A", self.t, 1, reopened_by="B"),
                              claim("B", self.t + timedelta(hours=1), 2, opened_by="B", reopened_by="C"),
                              claim("D", self.t + timedelta(hours=2), 3, opened_by="C")], 3)
        self.assertFalse(r.get("needs_decision"))
        self.assertEqual(r["proofreader"], "D")


def listing(pages):
    """pages = {n: claims}; every page is Proofread now."""
    def f(domain, base, start, end, known_revs=None, deadline=None):
        out = {}
        for n, cl in pages.items():
            latest = max(c["rev_id"] for c in cl) + 100
            if known_revs and known_revs.get(n) == latest:
                out[n] = {"page_number": n, "page_title": f"Page:{base}/{n}", "unchanged": True, "rev_latest": latest}
                continue
            res = W.resolve_claims(cl, 3)
            out[n] = {"page_number": n, "page_title": f"Page:{base}/{n}", "level": 3, "claims": cl,
                      "validator": None, "rev_latest": latest, **res}
        return out, True
    return f


class HeldPageTests(Base):
    def setUp(self):
        super().setUp()
        t = utcnow() - timedelta(days=2)
        self.pages = {1: [claim("Alice", t, 11, reopened_by="Bob"), claim("Bob", t + timedelta(hours=1), 12, opened_by="Bob")],
                      2: [claim("Carol", t, 21)]}
        self.cid = self.make_contest(review=False)
        self.sync()

    def sync(self):
        A.fetch_live_book_pages_from_wiki = listing(self.pages)
        self.c.post(f"/api/contests/{self.cid}/sync", json={"force": True})

    def page(self, n):
        with A.app.app_context():
            p = ContestPage.query.filter_by(contest_id=self.cid, page_number=n).first()
            return {"id": p.id, "status": p.review_status, "user": p.proofreader, "decision": p.credit_decision,
                    "reason": p.revert_reason}

    def points(self):
        return {r["username"]: r["points"] for r in self.c.get(f"/api/contests/{self.cid}").json["leaderboard"]}

    def decide(self, choice, who="Admin"):
        self.login(who)
        return self.c.post(f"/api/contests/{self.cid}/pages/{self.page(1)['id']}/credit-decision", json={"choice": choice})

    def test_held_until_decided_and_earns_nothing(self):
        self.assertEqual(self.page(1)["status"], "held")
        self.assertEqual(self.points(), {"Carol": 3})
        d = self.c.get(f"/api/contests/{self.cid}").json
        self.assertEqual(d["held_waiting"], 1)
        self.assertTrue(d["can_decide_credit"])
        h = d["held"][0]
        self.assertEqual((h["first"]["user"], h["second"]["user"]), ("Alice", "Bob"))

    def test_each_decision_and_it_survives_the_next_sync(self):
        self.assertTrue(self.decide("second").json["success"])
        self.assertEqual(self.points().get("Bob"), 3)
        self.sync()
        with A.app.app_context():               # force a fresh look at the page history
            ContestPage.query.update({"last_rev_id": None})
            db.session.commit()
        self.sync()
        self.assertEqual((self.page(1)["status"], self.page(1)["user"]), ("pending_review", "Bob"))
        self.assertTrue(self.decide("first").json["success"])
        self.assertEqual(self.points().get("Alice"), 3)
        self.assertEqual(self.points().get("Bob", 0), 0)
        self.assertTrue(self.decide("none").json["success"])
        self.assertEqual((self.page(1)["status"], self.page(1)["reason"]), ("reverted", "no_credit"))
        with A.app.app_context():
            ContestPage.query.update({"last_rev_id": None})
            db.session.commit()
        self.sync()
        self.assertEqual(self.page(1)["status"], "reverted")
        self.assertEqual(self.points().get("Alice", 0), 0)
        with A.app.app_context():
            self.assertTrue(A.AuditLog.query.filter_by(contest_id=self.cid, action="credit_decided").count())

    def test_a_new_case_on_the_page_is_held_again(self):
        self.decide("first")
        t = utcnow() - timedelta(hours=5)
        self.pages[1] = self.pages[1][:1] + [claim("Bob", t, 13, opened_by="Bob")]
        self.sync()
        self.assertEqual((self.page(1)["status"], self.page(1)["decision"]), ("held", None))

    def test_a_decision_of_an_earlier_version_stands(self):
        # Bob reopened the page twice; the earlier version looked at the last time (rev 12), this one at the first
        self.decide("second")
        with A.app.app_context():
            p = ContestPage.query.filter_by(contest_id=self.cid, page_number=1).one()
            d = json.loads(p.credit_dispute)
            d["second"]["rev"] = int(d["second"]["rev"]) + 50
            d["key"] = f"{d['first']['rev']}|{d['second']['rev']}"
            p.credit_dispute, p.review_status, p.last_rev_id = json.dumps(d), "accepted", None
            db.session.commit()
        self.sync()
        self.assertEqual((self.page(1)["status"], self.page(1)["user"], self.page(1)["decision"]), ("accepted", "Bob", "second"))

    def test_only_reviewers_outside_the_case_decide(self):
        self.assertEqual(self.decide("first", who="Stranger").status_code, 403)
        with A.app.app_context():
            c = db.session.get(Contest, self.cid)
            c.juries = "Admin, Rev, Bob"
            db.session.commit()
        self.assertEqual(self.decide("first", who="Bob").json.get("error_code"), "own_page_review")
        self.assertTrue(self.decide("second", who="Rev").json["success"])

    def test_page_no_longer_in_dispute_is_listed_as_usual(self):
        t = utcnow() - timedelta(hours=5)
        self.pages[1] = self.pages[1] + [claim("Dan", t, 14, opened_by="Bob")]
        self.pages[1][1]["reopened_by"] = "Bob"
        self.sync()
        p = self.page(1)
        self.assertEqual((p["status"], p["user"]), ("pending_review", "Dan"))
        with A.app.app_context():
            self.assertIsNone(ContestPage.query.filter_by(contest_id=self.cid, page_number=1).first().credit_dispute)


class RulesVersionTests(Base):
    def test_old_decisions_are_checked_again_once(self):
        t = utcnow() - timedelta(days=2)
        pages = {1: [claim("Alice", t, 11, reopened_by="Alice"), claim("Bob", t + timedelta(hours=1), 12, opened_by="Alice")]}
        cid = self.make_contest(review=False)
        with A.app.app_context():
            self.assertEqual(db.session.get(Contest, cid).rules_version, A.RULES_VERSION)
        A.fetch_live_book_pages_from_wiki = listing(pages)
        self.c.post(f"/api/contests/{cid}/sync", json={"force": True})
        with A.app.app_context():
            # as if older rules had given the page to Alice and the page never changed since
            p = ContestPage.query.filter_by(contest_id=cid, page_number=1).first()
            p.proofreader = "Alice"
            c = db.session.get(Contest, cid)
            c.rules_version = None
            db.session.commit()
        seen = []
        inner = listing(pages)

        def spy(*a, **k):
            seen.append(dict(k.get("known_revs") or {}))
            return inner(*a, **k)
        A.fetch_live_book_pages_from_wiki = spy
        self.c.post(f"/api/contests/{cid}/sync", json={"force": True})
        self.assertEqual(seen[0], {})
        with A.app.app_context():
            self.assertEqual(ContestPage.query.filter_by(contest_id=cid, page_number=1).first().proofreader, "Bob")
            self.assertEqual(db.session.get(Contest, cid).rules_version, A.RULES_VERSION)
        self.c.post(f"/api/contests/{cid}/sync", json={"force": True})
        self.assertTrue(seen[1])                 # only once: later syncs skip unchanged pages again

    def test_backup_keeps_the_decision(self):
        import backup_engine as B
        self.assertIn("credit_decision", B.PAGE_FIELDS)
        self.assertIn("held", B.VALID_PAGE_STATUSES)
        json.dumps(B.PAGE_FIELDS)
