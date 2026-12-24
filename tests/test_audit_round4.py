"""Defects found by the fourth round of the audit."""
import os
import sys
import unittest
from datetime import timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_app import A  # noqa: E402
from test_audit_round2 import Round2  # noqa: E402
from models import Contest, ContestPage, UserRename, db, utcnow  # noqa: E402
import wiki_engine as W  # noqa: E402


class DisputeTests(Round2):
    """Who earns a page that somebody reopened and proofread again themself."""

    @staticmethod
    def claims(*rows):
        out, t = [], utcnow() - timedelta(hours=50)
        for n, (user, changed, opened_by, reopened_by) in enumerate(rows, 1):
            out.append({"proofreader": user, "proofread_time": t + timedelta(hours=n), "rev_id": n, "in_window": True,
                        "content_changed": changed, "reopened_by": reopened_by, "opened_by": opened_by, "hidden": False})
        return out

    def dispute(self, *rows, level=3):
        d = W.resolve_claims(self.claims(*rows), level).get("dispute")
        return d and (d["first"]["rev"], d["second"]["rev"])

    def test_the_first_reopening_it_again_settles_nothing(self):
        two = (("Alice", True, None, "Bob"), ("Bob", True, "Bob", "Alice"))
        self.assertEqual(self.dispute(*two[:1], ("Bob", True, "Bob", None)), (1, 2))
        self.assertEqual(self.dispute(*two, ("Alice", True, "Alice", None)), (1, 2))

    def test_a_status_flip_afterwards_settles_nothing(self):
        self.assertEqual(self.dispute(("Alice", True, None, "Bob"), ("Bob", True, "Bob", "Xeno"), ("Yuri", False, "Xeno", None)), (1, 2))

    def test_work_after_a_status_flip_is_held(self):
        self.assertEqual(self.dispute(("Alice", False, None, "Bob"), ("Bob", True, "Bob", None)), (1, 2))
        self.assertIsNone(self.dispute(("Alice", False, None, "Bob"), ("Bob", False, "Bob", None)))
        self.assertIsNone(self.dispute(("Alice", False, None, "Bob"), ("Bob", True, "Bob", "X"), level=1))

    def test_one_question_stays_the_same_question(self):
        two = [("Alice", True, None, "Bob"), ("Bob", True, "Bob", "Bob")]
        self.assertEqual(self.dispute(*two, ("Bob", False, "Bob", None)), (1, 2))
        after = self.claims(*two, ("Bob", True, "Bob", None))
        after[2]["in_window"] = False           # the same again after the end
        self.assertEqual(W.resolve_claims(after, 3)["dispute"]["second"]["rev"], 2)

    def test_status_flips_beside_a_dispute(self):
        self.assertEqual(self.dispute(("Alice", True, None, "Dan"), ("Cat", False, "Dan", "Bob"), ("Bob", True, "Bob", None)), (1, 3))
        self.assertEqual(self.dispute(("Alice", False, None, "Bob"), ("Bob", True, "Bob", "Cat"), ("Dan", False, "Cat", None)), (1, 2))

    def test_the_owner_of_the_text_is_who_counts(self):
        r = W.resolve_claims(self.claims(("Alice", True, None, "Dan"), ("Bob", False, "Dan", "Bob"), ("Cat", False, "Bob", None)), 3)
        self.assertEqual((r["proofreader"], r["credit_note"]), ("Alice", "restored"))
        r = W.resolve_claims(self.claims(("Alice", True, None, "Dan"), ("Bob", False, "Dan", "Alice"), ("Cat", False, "Alice", None)), 3)
        self.assertEqual(r["reason"], "status_only_edit")       # she reopened it herself

    def test_a_decision_survives_a_moment_below_proofread(self):
        cid = self.make_contest(entries={})
        self.sync(cid, "")
        self.login("Admin")
        pid = self.pid(cid)
        url = f"/api/contests/{cid}/pages/{pid}/credit-decision"
        self.assertTrue(self.c.post(url, json={"choice": "second"}).json["success"])
        held = A.fetch_live_book_pages_from_wiki

        def low(*a, **k):
            return {1: {"page_number": 1, "page_title": "Page:Book.pdf/1", "level": 1, "eligible": False,
                        "reason": "reverted", "rev_latest": 3}}, True
        with A.app.app_context():
            c = db.session.get(Contest, cid)
            A.fetch_live_book_pages_from_wiki = low
            A.sync_contest_books(c)
        self.assertEqual(self.c.post(url, json={"choice": "first"}).json["error_code"], "no_dispute")
        with A.app.app_context():
            c = db.session.get(Contest, cid)
            A.fetch_live_book_pages_from_wiki = held
            A.sync_contest_books(c)
        self.assertEqual(self.cols(pid, "proofreader", "credit_decision", "review_status"), ("Bob", "second", "pending_review"))

    def test_nobody_can_be_decided_again_when_the_first_is_excluded(self):
        cid = self.make_contest(entries={})
        self.sync(cid, "Alice")
        self.login("Admin")
        pid = self.pid(cid)
        url = f"/api/contests/{cid}/pages/{pid}/credit-decision"
        self.c.post(url, json={"choice": "none"})
        with A.app.app_context():
            A.forget_page_revs(contest_id=cid)
            db.session.commit()
            A.sync_contest_books(db.session.get(Contest, cid))
        self.assertTrue(self.c.post(url, json={"choice": "second"}).json["success"])

    def sync(self, cid, excluded):
        t = utcnow() - timedelta(hours=5)
        d = {"first": {"user": "Alice", "rev": 1, "time": t.isoformat()}, "second": {"user": "Bob", "rev": 2, "time": t.isoformat()}}

        def read(*a, known_revs=None, **k):
            if (known_revs or {}).get(1) == 2:
                return {1: {"page_number": 1, "page_title": "Page:Book.pdf/1", "unchanged": True, "rev_latest": 2}}, True
            return {1: {"page_number": 1, "page_title": "Page:Book.pdf/1", "level": 3, "eligible": True, "proofreader": "Alice",
                        "rev_id": 1, "rev_latest": 2, "proofread_time": t, "needs_decision": True, "dispute": dict(d)}}, True
        A.fetch_live_book_pages_from_wiki = read
        with A.app.app_context():
            Contest.query.filter_by(id=cid).update({"excluded_users": excluded})
            db.session.commit()
            for _ in range(2):
                A.sync_contest_books(db.session.get(Contest, cid))
            p = ContestPage.query.filter_by(contest_id=cid).first()
            return p and p.review_status

    def test_held_while_one_of_the_two_may_earn_it(self):
        self.assertEqual(self.sync(self.make_contest(entries={}), "Alice"), A.HELD)
        self.assertIsNone(self.sync(self.make_contest(entries={}), "Alice, Bob"))


class ReviewTests(Round2):
    def test_a_second_correction_of_an_accepted_page_is_saved(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1)}, jury_mode="in_app_validate")
        pid, sent = self.pid(cid), []
        self.decide(cid, pid)
        self.assertTrue(self.decide(cid, pid)["duplicate"])
        real = A.edit_wikisource_live
        A.edit_wikisource_live = lambda **k: sent.append(k) or real(**k)
        r = self.c.post(f"/api/contests/{cid}/jury/submit",
                        json={"page_id": pid, "decision": "accepted", "body": "better", "text_changed": True}).json
        self.assertEqual((r.get("duplicate"), len(sent)), (None, 1))


class RenameTests(Round2):
    def rename(self, old, new, **ago):
        with A.app.app_context():
            A.record_user_rename("bn.wikisource.org", old, new, utcnow() - timedelta(**ago), log_id=UserRename.query.count() + 1)
            db.session.commit()

    def restore(self, cid, raw):
        return self.c.post(f"/api/contests/{cid}/restore", data=raw, content_type="application/json").json

    def test_a_rename_applied_while_the_wiki_is_read(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1)})
        pid = self.pid(cid)
        self.decide(cid, pid)
        read = A.fetch_live_book_pages_from_wiki

        def slow(*a, **k):
            answer = read(*a, **k)
            self.rename("Alice", "Alicia", minutes=1)
            return answer
        with A.app.app_context():
            A.forget_page_revs(contest_id=cid)
            db.session.commit()
            c = db.session.get(Contest, cid)
            A.fetch_live_book_pages_from_wiki = slow
            with self.assertRaises(A.RulesChanged):
                A.sync_book_with_wikisource(c, c.books[0])
            db.session.rollback()
        self.assertEqual(self.cols(pid, "proofreader", "review_status"), ("Alicia", "accepted"))

    def test_a_restore_repeats_only_renames_the_backup_does_not_know(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1)})
        self.rename("Rev", "Rev0", hours=2)
        with A.app.app_context():
            Contest.query.update({"juries": "Rev"})         # somebody else took the name
            db.session.commit()
        self.login("Admin")
        raw = self.c.get(f"/api/contests/{cid}/backup.json").get_data()
        self.rename("Alice", "Alicia", hours=1)
        self.assertTrue(self.restore(cid, raw)["success"])
        with A.app.app_context():
            self.assertEqual(db.session.get(Contest, cid).juries, "Rev")
            self.assertEqual(ContestPage.query.filter_by(contest_id=cid).one().proofreader, "Alicia")

    def test_a_backup_of_another_wiki_is_refused(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1)})
        self.login("Admin")
        raw = self.c.get(f"/api/contests/{cid}/backup.json").get_data()
        with A.app.app_context():
            Contest.query.update({"wiki_domain": "hi.wikisource.org"})
            db.session.commit()
        self.assertEqual(self.restore(cid, raw)["problems"], ["different_wiki"])

    def test_the_page_of_somebody_who_took_an_old_name(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1)}, validate_points=1)
        self.rename("Bob", "Bob0", hours=1)
        self.set_pages(validator="Bob", wiki_level=4)
        self.assertEqual(self.c.get(f"/api/contests/{cid}/user/Bob/pages").json["username"], "Bob")


class ReviewerChangeTests(Round2):
    def test_only_pages_it_can_matter_for_are_read_again(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1), 2: ("Alice", 3, 2)})
        with A.app.app_context():
            ContestPage.query.filter_by(page_number=2).update({"credit_note": "takeover"})
            Contest.query.update({"closed_at": utcnow(), "last_synced_at": utcnow()})
            db.session.commit()
        self.login("Admin")
        self.c.post(f"/api/contests/{cid}/config", json={"admins": "Admin, New"})
        self.assertIsNotNone(self.cols(self.pid(cid, 1), "last_rev_id")[0])
        self.assertIsNone(self.cols(self.pid(cid, 2), "last_rev_id")[0])
        with A.app.app_context():
            self.assertIsNotNone(db.session.get(Contest, cid).last_synced_at)


if __name__ == "__main__":
    unittest.main()
