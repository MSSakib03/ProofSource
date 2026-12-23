"""Defects found by the round-by-round audit."""
import os
import sys
import unittest
from datetime import timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_app import A, Base, live  # noqa: E402
from models import Contest, ContestPage, IndexBook, db, utcnow  # noqa: E402
import manage  # noqa: E402
import wiki_engine as W  # noqa: E402


class ReservePageStatusTests(Base):
    def reserve(self, **cols):
        cid = self.make_contest(entries={})
        with A.app.app_context():
            Contest.query.filter_by(id=cid).update(cols)
            db.session.commit()
        self.login("Alice")
        return self.c.post(f"/api/contests/{cid}/reserve-page", json={}).json.get("error_code")

    def test_only_while_the_contest_runs(self):
        now = utcnow()
        self.assertEqual(self.reserve(closed_at=now), "contest_closed")
        self.assertEqual(self.reserve(end_time=now - timedelta(hours=1)), "contest_ended")
        self.assertEqual(self.reserve(start_time=now + timedelta(hours=1)), "contest_not_started")


class LastMinuteTests(Base):
    def test_the_last_minute_belongs_to_the_contest(self):
        cid = self.make_contest(entries={})
        with A.app.app_context():
            c = db.session.get(Contest, cid)
            end = c.end_time = utcnow().replace(second=0, microsecond=0)
            self.assertEqual(A.contest_status(c, end + timedelta(seconds=58)), "running")
            self.assertEqual(A.contest_status(c, end + timedelta(seconds=60)), "ended")
            db.session.rollback()


class LongSyncTests(Base):
    def test_the_command_line_sync_works_in_slices(self):
        cid = self.make_contest(entries={})
        calls, real = [], A.sync_contest_books

        def slices(c, full=False, deadline=None):
            calls.append(deadline)
            return {"skipped": False, "partial": len(calls) < 3}
        A.sync_contest_books = slices
        try:
            with A.app.app_context():
                self.assertFalse(manage.sync_to_the_end(A, db.session.get(Contest, cid))["partial"])
        finally:
            A.sync_contest_books = real
        self.assertEqual(len(calls), 3)
        self.assertNotIn(None, calls)


class Answer:
    status_code, text, headers = 200, "", {}

    def __init__(self, js):
        self.js = js

    def json(self):
        return self.js


class NativeDigitTests(Base):
    """Many wikis number their pages in their own digits: পাতা:Book.pdf/১২ on bn.wikisource."""

    def test_page_numbers_in_any_script(self):
        n = W.page_number_of
        self.assertEqual(n("পাতা:Book.pdf/১২", "Book.pdf"), 12)
        self.assertEqual(n("पृष्ठ:Book.pdf/३", "Book.pdf"), 3)
        self.assertEqual(n("Page:Book.pdf/12", "Book.pdf"), 12)
        for other in ("Page:Book.pdf/012", "Page:Book.pdf/১2", "Page:Book.pdf/²", "Page:Book.pdf/12/notes", "Page:Other.pdf/12", "Page:Book.pdf"):
            self.assertIsNone(n(other, "Book.pdf"), other)

    def listing(self, *answers):
        left = list(answers)
        with mock.patch.object(W, "get_namespace_prefixes", lambda d: {"resolved": True, "page": "পাতা", "page_ns_id": 104}), \
                mock.patch.object(W.requests, "get", lambda *a, **k: Answer(left.pop(0))):
            return W.list_book_pages("bn.wikisource.org", "Book.pdf")

    @staticmethod
    def page(title, rev, level):
        return {"title": title, "revisions": [{"revid": rev, "timestamp": "2026-12-20T10:00:00Z"}], "proofread": {"quality": level}}

    def test_the_book_listing_reads_them_over_several_answers(self):
        found, complete = self.listing(
            {"query": {"pages": {"1": self.page("পাতা:Book.pdf/১", 11, 3)}}, "continue": {"gapcontinue": "x"}},
            {"query": {"pages": {"2": self.page("পাতা:Book.pdf/১০", 12, 4)}}})
        self.assertTrue(complete)
        self.assertEqual({k: (v["title"], v["rev"], v["level"]) for k, v in found.items()},
                         {1: ("পাতা:Book.pdf/১", 11, 3), 10: ("পাতা:Book.pdf/১০", 12, 4)})

    def test_a_failed_answer_is_not_a_complete_listing(self):
        found, complete = self.listing({"query": {"pages": {"1": self.page("পাতা:Book.pdf/১", 11, 3)}}, "continue": {"gapcontinue": "x"}},
                                       {"error": {"code": "ratelimited"}})
        self.assertFalse(complete)

    def test_a_new_page_gets_the_digits_of_its_neighbours(self):
        with mock.patch.object(W, "get_namespace_prefixes", lambda d: {"page": "পাতা"}):
            self.assertEqual(W.page_title_for("bn.wikisource.org", "Book.pdf", 25, {1: "পাতা:Book.pdf/১"}), "পাতা:Book.pdf/২৫")


class ReserveRaceTests(Base):
    def reserve(self, levels, **book):
        cid = self.make_contest(entries={})
        with A.app.app_context():
            IndexBook.query.filter_by(contest_id=cid).update({"total_pages": 1, **book})
            db.session.commit()
        self.login("Alice")
        with mock.patch.object(A, "fetch_all_existing_page_levels", levels):
            return self.c.post(f"/api/contests/{cid}/reserve-page", json={})

    def test_an_unreadable_wiki_is_not_a_finished_book(self):
        def down(*a):
            raise W.WikiUnavailable("bn")
        r = self.reserve(down)
        self.assertEqual((r.status_code, r.json["error_code"]), (502, "wiki_unavailable"))

    def test_a_finished_book(self):
        self.assertEqual(self.reserve(lambda *a: {1: 3}).json["error_code"], "no_unproofread_pages")

    def test_a_book_outside_its_own_dates_is_not_offered(self):
        soon = utcnow() + timedelta(days=2)
        self.assertEqual(self.reserve(lambda *a: {}, start_time=soon).json["error_code"], "no_active_book")

    def test_two_people_never_get_the_same_page(self):
        cid = self.make_contest(entries={})
        with A.app.app_context():
            b, now = IndexBook.query.filter_by(contest_id=cid).one().id, utcnow()
            self.assertTrue(A._reserve(cid, b, 5, "Page:Book.pdf/5", "Alice", now))
            self.assertFalse(A._reserve(cid, b, 5, "Page:Book.pdf/5", "Bob", now))
            self.assertTrue(A._reserve(cid, b, 5, "Page:Book.pdf/5", "Bob", now + timedelta(minutes=21)))


class RankTests(unittest.TestCase):
    def test_equal_people_share_a_place(self):
        def row(name, points, accepted=0, submitted=0):
            return {"username": name, "points": points, "accepted": accepted, "submitted": submitted}
        board = A.rank_rows([row("D", 1), row("C", 5, 1, 2), row("B", 5, 1, 2), row("A", 9)])
        self.assertEqual([(r["username"], r["rank"]) for r in board], [("A", 1), ("B", 2), ("C", 2), ("D", 4)])


class SettingsDuringSyncTests(Base):
    def test_a_sync_is_discarded_when_the_rules_changed_meanwhile(self):
        cid = self.make_contest(entries={})
        pages = live({1: ("Alice", 3, 10)})

        def slow(*a, **k):
            Contest.query.filter_by(id=cid).update({"excluded_users": "Alice"})      # saved by an admin during the reading
            db.session.commit()
            return pages(*a, **k)
        with A.app.app_context(), mock.patch.object(A, "fetch_live_book_pages_from_wiki", slow):
            c = db.session.get(Contest, cid)
            with self.assertRaises(A.RulesChanged):
                A.sync_book_with_wikisource(c, c.books[0])
            db.session.rollback()
            self.assertEqual(ContestPage.query.filter_by(contest_id=cid, proofreader="Alice").count(), 0)


class ExplicitDecisionTests(Base):
    def test_close_and_approve_need_a_value(self):
        cid = self.make_contest(entries={})
        for path, who in (("approve", "Sysop"), ("close", "Admin")):
            self.login(who)
            self.assertEqual(self.c.post(f"/api/contests/{cid}/{path}", json={}).json["error_code"], "invalid_value", path)

    def test_a_book_cannot_be_added_twice(self):
        cid = self.make_contest(entries={})
        r = self.c.post(f"/api/contests/{cid}/books", json={"title": "Index:Book.pdf"})
        self.assertEqual((r.status_code, r.json["error_code"]), (409, "book_exists"))

    def test_a_partial_save_keeps_the_other_settings(self):
        cid = self.make_contest(entries={})
        before = self.c.get(f"/api/contests/{cid}").json["contest"]
        self.assertTrue(self.c.post(f"/api/contests/{cid}/config", json={"description": "x"}).json["success"])
        after = self.c.get(f"/api/contests/{cid}").json["contest"]
        self.assertEqual({k for k in before if before[k] != after[k]}, {"description"})


class NoticeSizeTests(Base):
    def test_only_the_named_pages_are_marked_as_told(self):
        c = Contest(title="T", wiki_domain="bn.wikisource.org")
        pages = [ContestPage(id=i, page_title=f"Page:Book.pdf/{i}", jury_note="n" * 900) for i in range(1, 60)]
        d = A.build_notice(c, {"needs_fix": pages, "rejected": []})
        self.assertLess(len(d["page_ids"]), len(pages))
        self.assertLessEqual(len(d["text"]), A.LEN_TEXT)
        self.assertEqual(d["text"].count("[["), len(d["page_ids"]))


class SharedFileTests(Base):
    def test_files_for_everybody_carry_no_login_cookie(self):
        self.login("Alice")
        for url in ("/ui.js", "/i18n/en.js", "/static/css/app.css"):
            r = self.c.get(url)
            self.assertEqual((r.status_code, r.headers.get("Set-Cookie")), (200, None), url)


if __name__ == "__main__":
    unittest.main()
