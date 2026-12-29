"""Defects found by the seventh to ninth rounds of the audit."""
import os
import sys
import unittest
from datetime import timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_app import A  # noqa: E402
from test_audit_round2 import Round2  # noqa: E402
from test_wiki_edit_safety import FakeWiki, edit  # noqa: E402
import backup_engine  # noqa: E402
import wiki_engine  # noqa: E402
from models import UserRename, db, utcnow  # noqa: E402


class ToolAdminNames(Round2):
    def later(self, *renames):
        with A.app.app_context():
            UserRename.query.delete()
            for i, (old, new, day) in enumerate(renames):
                db.session.add(UserRename(wiki_domain="en.wikisource.org", old_name=old, new_name=new, log_id=i + 1,
                                          renamed_at=utcnow() - timedelta(days=100 - day), source="log"))
            db.session.commit()
            try:
                return A._later_names("Root")
            finally:
                UserRename.query.delete()
                db.session.commit()

    def test_only_the_same_account_is_followed(self):
        self.assertEqual(self.later(("Root", "New", 1), ("New", "Newer", 2)), {"New", "Newer"})
        self.assertEqual(self.later(("Root", "Old owner", 1), ("Me", "Root", 2)), set())        # the name had another owner
        self.assertEqual(self.later(("New", "Stranger", 1), ("Root", "New", 2)), {"New"})       # so had the new name
        self.assertEqual(self.later(("Root", "One", 1), ("Root", "Two", 5)), set())             # which of the two? neither


class SmallOnes(Round2):
    def test_the_trailing_slash_never_leads_to_another_site(self):
        c = A.app.test_client()
        for path in ("/%09/evil.example/", "/x%0a/", "/%0d/evil.example/", "/x%5cy/"):
            r = c.get(path)
            self.assertEqual((r.status_code, r.headers.get("Location")), (404, None), path)
        self.assertEqual(c.get("/contest/bn/x/").headers["Location"], "/contest/bn/x")

    def test_the_user_prefix_is_not_part_of_a_name(self):
        self.assertEqual(A.split_users("User:Ann, user: Bob\nCy, ,User:"), ["Ann", "Bob", "Cy"])

    def test_a_huge_number_in_the_address_finds_nothing(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1)})
        self.login("Rev")
        for q in ("book_id", "page_id", "after_page", "after_book"):
            r = self.c.get(f"/api/contests/{cid}/jury/next-page?peek=1&{q}=99999999999999999999")
            self.assertEqual(r.status_code, 200, q)

    def test_a_late_decision_does_not_replace_an_unseen_one(self):
        page = mock.Mock(review_status="rejected", reviewed_by="Rev")
        since = A._decided_since
        self.assertTrue(since(page, "pending_review", "", "Admin"))
        self.assertTrue(since(page, "rejected", "Other", "Admin"))
        self.assertFalse(since(page, "rejected", "Rev", "Admin"))              # seen, and decided anew on purpose
        self.assertFalse(since(page, "pending_review", "", "Rev"))             # one's own
        self.assertFalse(since(page, None, None, "Admin"))                     # an older client

    def test_rejecting_never_lowers_a_page_edited_since(self):
        fake = FakeWiki(revid=9, level=3, text="corrected")
        r = edit(fake, level=1, base_revid=5)
        self.assertEqual((r["saved_on_wiki"], r.get("skipped"), fake.posts), (False, True, []))

    def test_an_unreadable_page_says_so(self):
        with mock.patch.object(wiki_engine.requests, "get", side_effect=OSError), \
                mock.patch.object(wiki_engine.requests, "post", side_effect=OSError):
            self.assertTrue(wiki_engine.fetch_page_content_and_image("bn.wikisource.org", "B.pdf", 1, "Page:B.pdf/1")["unread"])

    def test_summaries_are_compared_as_the_wiki_stores_them(self):
        self.assertEqual(wiki_engine._comment_key("প্রতিযোগিতা\u09df  x"), wiki_engine._comment_key("প্রতিযোগিতা\u09af\u09bc x"))

    def test_one_kind_of_snapshot_never_pushes_out_another(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d, mock.patch.object(backup_engine, "backup_dir", lambda: d), \
                mock.patch.object(backup_engine, "SNAPSHOT_KEEP", 2):
            names = ["db-auto-20260101-000000.sqlite"] + [f"db-pre-restore-2026010{i}-000000.sqlite" for i in range(2, 6)]
            for i, n in enumerate(names):
                open(os.path.join(d, n), "w").close()
                os.utime(os.path.join(d, n), (i, i))
            backup_engine._prune_snapshots()
            self.assertEqual(sorted(os.listdir(d)), [names[0], names[3], names[4]])


if __name__ == "__main__":
    unittest.main()
