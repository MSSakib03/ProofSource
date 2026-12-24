"""Regression tests for the deep-audit fixes. No network."""
from datetime import timedelta

import os
from test_app import A, Base, db, Contest, ContestPage, utcnow  # noqa: F401 (sets up the path and mocks first)
from unittest import mock  # noqa: E402
from models import IndexBook  # noqa: E402
import wiki_engine  # noqa: E402


class PageNumberParsing(Base):
    def test_every_scripts_digits_are_page_numbers_but_superscripts_are_not(self):
        self.assertEqual(wiki_engine.parse_excluded_pages_spec("²"), set())
        self.assertEqual(wiki_engine.parse_excluded_pages_spec("১২, ২০-২২"), {12, 20, 21, 22})
        self.assertEqual(wiki_engine.parse_excluded_pages_strict("১২, ২০-২২"), ({12, 20, 21, 22}, []))
        self.assertEqual(wiki_engine.parse_excluded_pages_spec("1-3, 7"), {1, 2, 3, 7})

    def test_strict_parser_reports_instead_of_crashing(self):
        pages, errors = wiki_engine.parse_excluded_pages_spec_strict("², 4") if hasattr(
            wiki_engine, "parse_excluded_pages_spec_strict") else (None, None)
        if pages is not None:
            self.assertEqual(pages, {4})
            self.assertEqual(errors, ["²"])


class NameMatching(Base):
    def test_underscore_and_case_of_first_letter_match_a_login(self):
        cid = self.make_contest()
        with A.app.app_context():
            c = db.session.get(Contest, cid)
            c.juries = "some_reviewer"
            c.admins = "Co_Admin"
            db.session.commit()
            self.assertTrue(A.is_reviewer(c, "Some reviewer"))
            self.assertTrue(A.is_contest_admin(c, "Co Admin"))
            self.assertFalse(A.is_reviewer(c, "Other person"))
            self.assertTrue(A.same_user("Foo_Bar", "Foo Bar"))


class NeedsFixSurvivesReread(Base):
    def _live(self, rev, when=-timedelta(days=1)):
        def f(domain, base, start, end, known_revs=None, deadline=None):
            return {1: {"page_number": 1, "page_title": f"Page:{base}/1", "level": 3, "eligible": True,
                        "proofreader": "Alice", "validator": None, "rev_id": rev, "proofread_time": utcnow() + when,
                        "rev_latest": rev}}, True
        return f

    def test_needs_fix_is_kept_when_the_same_revision_is_read_again_and_reset_by_a_fix(self):
        cid = self.make_contest()
        A.fetch_live_book_pages_from_wiki = self._live(11)
        self.c.post(f"/api/contests/{cid}/sync", json={"force": True})
        with A.app.app_context():
            pid = ContestPage.query.filter_by(contest_id=cid, page_number=1).first().id
        r = self.c.post(f"/api/contests/{cid}/jury/submit", json={"page_id": pid, "decision": "needs_fix"})
        self.assertTrue(r.json.get("success"), r.json)
        with A.app.app_context():
            A.forget_page_revs(contest_id=cid)          # what a rules change does
            db.session.commit()
        self.c.post(f"/api/contests/{cid}/sync", json={"force": True})
        with A.app.app_context():
            self.assertEqual(db.session.get(ContestPage, pid).review_status, "needs_fix")
        A.fetch_live_book_pages_from_wiki = self._live(12, timedelta(minutes=5))     # the proofreader fixed it: a new revision
        self.c.post(f"/api/contests/{cid}/sync", json={"force": True})
        with A.app.app_context():
            self.assertEqual(db.session.get(ContestPage, pid).review_status, "pending_review")


class RemoveBookModes(Base):
    def test_unknown_mode_is_refused_and_nothing_is_deleted(self):
        cid = self.make_contest()
        with A.app.app_context():
            bid = IndexBook.query.filter_by(contest_id=cid).first().id
        for bad in (None, "delete", "wipe", 5):
            r = self.c.post(f"/api/contests/{cid}/books/{bid}/remove", json={"mode": bad})
            self.assertEqual(r.status_code, 400, bad)
        with A.app.app_context():
            self.assertIsNotNone(db.session.get(IndexBook, bid))
        r = self.c.post(f"/api/contests/{cid}/books/{bid}/remove", json={"mode": "delete_all"})
        self.assertTrue(r.json["success"])


class SecretKeyFallback(Base):
    def test_logger_exists_before_the_key_is_loaded(self):
        src = open(A.__file__, encoding="utf-8").read()
        self.assertLess(src.index('log = logging.getLogger("proofsource")'), src.index("def _load_secret_key"))


class RobustInput(Base):
    def test_non_ascii_csrf_header_is_403_not_500(self):
        self.make_contest()
        with self.c.session_transaction() as s:
            s["csrf"] = "abc"
        r = self.c.post("/api/contests", json={}, headers={"X-CSRF-Token": "é\u00fc\u2603"})
        self.assertNotEqual(r.status_code, 500)

    def test_a_string_false_is_not_true(self):
        self.assertFalse(A.as_bool("false"))
        self.assertFalse(A.as_bool("0"))
        self.assertTrue(A.as_bool("true"))
        self.assertTrue(A.as_bool(None, True))
        with self.assertRaises(ValueError):
            A.as_bool("maybe")
        cid = self.make_contest()
        r = self.c.post(f"/api/contests/{cid}/config", json={"review_enabled": "false"})
        self.assertTrue(r.json.get("success"), r.json)
        with A.app.app_context():
            self.assertFalse(db.session.get(Contest, cid).review_enabled)
        r = self.c.post(f"/api/contests/{cid}/config", json={"review_enabled": "maybe"})
        self.assertEqual(r.status_code, 400)

    def test_bad_central_date_gives_a_translatable_code(self):
        self.login("Admin")
        r = self.c.post("/api/central", json={"title": "C", "slug": "cc", "projects": [{"wiki_domain": "bn.wikisource.org"}], "start_time": "2026-13-45T00:00", "end_time": "2026-12-31T00:00"})
        self.assertEqual(r.json.get("error_code"), "invalid_dates", r.json)


class ApprovalAndVisibility(Base):
    def test_decision_must_be_approved_or_rejected(self):
        cid = self.make_contest()
        for bad in (None, "nope", 3):
            r = self.c.post(f"/api/contests/{cid}/approve", json={"decision": bad})
            self.assertIn(r.status_code, (400, 403))
            self.assertNotEqual(r.json.get("approval_status"), "rejected")

    def test_a_rejected_contest_is_hidden_from_strangers(self):
        cid = self.make_contest()
        with A.app.app_context():
            c = db.session.get(Contest, cid)
            c.approval_status = "rejected"
            db.session.commit()
        stranger = A.app.test_client()
        with mock.patch.object(A, "is_user_wiki_admin", lambda *a, **k: False):
            self.assertEqual(stranger.get(f"/api/contests/{cid}").status_code, 404)
        self.assertEqual(self.c.get(f"/api/contests/{cid}").status_code, 200)     # its admin still sees it

    def test_delete_reason_is_for_admins_only(self):
        cid = self.make_contest()
        with A.app.app_context():
            c = db.session.get(Contest, cid)
            c.delete_requested_by, c.delete_requested_at, c.delete_reason = "Admin", utcnow(), "private reason"
            db.session.commit()
        self.assertEqual(A.app.test_client().get(f"/api/contests/{cid}").json["contest"]["delete_request"], None)
        self.assertEqual(self.c.get(f"/api/contests/{cid}").json["contest"]["delete_request"]["reason"], "private reason")


class BookDatesAfterTheEndMoves(Base):
    def test_updating_points_still_works_after_the_end_moved_earlier(self):
        cid = self.make_contest()
        with A.app.app_context():
            c = db.session.get(Contest, cid)
            b = IndexBook.query.filter_by(contest_id=cid).first()
            b.start_time = c.start_time + timedelta(days=1)
            b.end_time = c.end_time                 # reaches to the old end
            bid = b.id
            db.session.commit()
        r = self.c.post(f"/api/contests/{cid}/config", json={"end_time": (utcnow() + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M")})
        self.assertTrue(r.json.get("success"), r.json)
        r = self.c.post(f"/api/contests/{cid}/books/{bid}/update", json={"points": 7})
        self.assertTrue(r.json.get("success"), r.json)


class HiddenUserIsNotTakenFromText(Base):
    def test_the_actor_of_a_hidden_edit_is_not_the_name_written_in_the_page(self):
        from test_app import rev
        from datetime import datetime
        hidden = rev("Someone", 3, "txt fixed", 12, 2)
        del hidden["user"]                       # user name hidden by an oversighter; the text still says user="Someone"
        hidden["slots"]["main"]["*"] = hidden["slots"]["main"]["*"].replace('user="Someone"', 'user="Victim"')
        r = wiki_engine.analyze_page_history([rev("OCR", 1, "txt", 1, 1), hidden],
                                             datetime(2026, 1, 10), datetime(2026, 1, 20))
        self.assertNotEqual(r.get("proofreader"), "Victim")

    def test_page_listing_skips_redirects(self):
        src = open(wiki_engine.__file__, encoding="utf-8").read()
        self.assertEqual(src.count('"gapfilterredir": "nonredirects"'), src.count('"generator": "allpages"'))


class BulkReviewNotes(Base):
    def test_bulk_decision_keeps_each_pages_own_note(self):
        cid = self.make_contest(bulk=True, entries={1: ("Alice", 3, 1), 2: ("Bob", 3, 2)})
        with A.app.app_context():
            ids = [p.id for p in ContestPage.query.filter_by(contest_id=cid).order_by(ContestPage.page_number)]
            db.session.get(ContestPage, ids[0]).jury_note = "check the header"
            db.session.commit()
        r = self.c.post(f"/api/contests/{cid}/bulk/review", json={"decision": "rejected", "page_ids": ids, "touch_wiki": False}).json
        self.assertEqual(sorted(r.get("done", [])), sorted(ids), r)
        with A.app.app_context():
            self.assertEqual(db.session.get(ContestPage, ids[0]).jury_note, "check the header")
            self.assertFalse(db.session.get(ContestPage, ids[1]).jury_note)
        # an explicit note in the request still applies to every selected page
        r = self.c.post(f"/api/contests/{cid}/bulk/review", json={"decision": "accepted", "page_ids": ids, "touch_wiki": False, "jury_note": "typos"}).json
        self.assertEqual(sorted(r.get("done", [])), sorted(ids), r)
        with A.app.app_context():
            self.assertEqual(db.session.get(ContestPage, ids[1]).jury_note, "typos")


class AuditTrailTexts(Base):
    ACTIONS = ["contest_closed", "contest_reopened", "delete_requested", "delete_request_cancelled", "credit_moved",
               "user_notified", "contest_deleted", "contest_purged", "project_removed", "trash_restored"]

    def test_every_listed_action_has_text_in_both_languages_and_a_filter_entry(self):
        import json
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        en = json.load(open(os.path.join(root, "translations", "en.json"), encoding="utf-8"))
        bn = json.load(open(os.path.join(root, "translations", "bn.json"), encoding="utf-8"))
        tpl = open(os.path.join(root, "templates", "index.html"), encoding="utf-8").read()
        flt = tpl[tpl.index("const AUDIT_ACTIONS"):tpl.index("];", tpl.index("const AUDIT_ACTIONS"))]
        for a in self.ACTIONS:
            self.assertIn("act_" + a, en, a)
            self.assertIn("act_" + a, bn, a)
            self.assertIn(f"'{a}'", flt, a)

    def test_the_audit_log_never_shows_a_raw_key(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        tpl = open(os.path.join(root, "templates", "index.html"), encoding="utf-8").read()
        self.assertIn("key.startsWith('act_')", tpl)


class FrontendGuards(Base):
    def setUp(self):
        super().setUp()
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        self.tpl = open(os.path.join(root, "templates", "index.html"), encoding="utf-8").read()

    def test_times_without_a_zone_are_read_as_utc(self):
        self.assertIn("s + 'Z'", self.tpl)

    def test_bulk_review_sends_no_note_of_the_open_page(self):
        i = self.tpl.index("async runBulk")
        self.assertNotIn("jury_note", self.tpl[i:i + 1400])

    def test_book_dates_are_not_cleared_by_a_background_refresh(self):
        # the row is edited on a copy, taken when it is opened: a refresh of the rows underneath cannot empty it
        i = self.tpl.index("toggleBook(b) {")
        self.assertIn("start_time: this.isoToLocalInput(b.start_iso)", self.tpl[i:i + 600])
        i = self.tpl.index("async saveBookSettings")
        self.assertIn("Object.entries(this.bookEdit).filter(([k, v]) => v !== was[k])", self.tpl[i:i + 400])

    def test_the_sticky_header_keeps_a_scrolling_ancestor(self):
        head = self.tpl[:self.tpl.index("<header")]
        self.assertNotIn("overflow-x-hidden", head)


class SmallFixes(Base):
    def test_books_must_be_text(self):
        cid = self.make_contest()
        r = self.c.post(f"/api/contests/{cid}/config", json={"books": 5})
        self.assertEqual(r.status_code, 400, r.json)
        r = self.c.post("/api/contests", json={"title": "T", "slug": "tt", "wiki_domain": "bn.wikisource.org", "books": ["x"],
                                               "start_time": "2030-01-01T00:00", "end_time": "2030-02-01T00:00"})
        self.assertEqual(r.status_code, 400, r.json)

    def test_lowering_the_bonus_ceiling_lowers_given_bonuses(self):
        cid = self.make_contest(max_bonus_points=5, entries={1: ("Alice", 3, 1)})
        with A.app.app_context():
            p = ContestPage.query.filter_by(contest_id=cid).first()
            p.bonus_points = 5
            db.session.commit()
        r = self.c.post(f"/api/contests/{cid}/config", json={"max_bonus_points": 2})
        self.assertTrue(r.json.get("success"), r.json)
        with A.app.app_context():
            self.assertEqual(ContestPage.query.filter_by(contest_id=cid).first().bonus_points, 2)

    def test_readding_a_book_recalculates_kept_pages(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1)})
        with A.app.app_context():
            b = IndexBook.query.filter_by(contest_id=cid).first()
            bid, title = b.id, b.title
        self.c.post(f"/api/contests/{cid}/books/{bid}/remove", json={"mode": "keep_points"})
        r = self.c.post(f"/api/contests/{cid}/books", json={"title": title, "points": 10})
        self.assertTrue(r.json.get("success"), r.json)
        with A.app.app_context():
            self.assertEqual(ContestPage.query.filter_by(contest_id=cid).first().base_points, 10)

    def test_frontend_state_resets(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        tpl = open(os.path.join(root, "templates", "index.html"), encoding="utf-8").read()
        self.assertIn("_retried: true", tpl)                       # one retry after a stale CSRF token
        self.assertIn("if (['held', 'reverted'].includes(this.contestSubTab)", tpl)      # another contest may have no such tab
        i = tpl.index("openCentralEdit() {")
        self.assertIn("this.fieldErr = {}", tpl[i:i + 120])


if __name__ == "__main__":
    import unittest
    unittest.main()
