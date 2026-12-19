"""Wiki edits never overwrite newer edits; MediaWiki-style name normalisation; batch revert moves on."""
from unittest import mock

from test_app import A, Base, db, Contest, ContestPage, utcnow  # noqa: F401
import wiki_engine


class FakeWiki:
    """Stands in for requests.Session: one page, whose current revision and text the test controls."""
    def __init__(self, revid, level, text, rights=("pagequality-admin",)):
        self.revid, self.level, self.text, self.rights = revid, level, text, list(rights)
        self.posts = []
        self.headers = {}

    def update(self, *a, **k):
        pass

    def wikitext(self):
        return f'<noinclude><pagequality level="{self.level}" user="Prev" /></noinclude>{self.text}<noinclude></noinclude>'

    def get(self, url, params=None, timeout=None):
        outer = self

        class R:
            def json(s):
                if params.get("meta") == "userinfo":
                    return {"query": {"userinfo": {"name": "Rev", "rights": outer.rights}}}
                if params.get("meta") == "tokens":
                    return {"query": {"tokens": {"csrftoken": "T"}}}
                return {"query": {"pages": {"1": {"revisions": [{"revid": outer.revid, "user": "Prev",
                                                                  "slots": {"main": {"*": outer.wikitext()}}}]}}}}
        return R()

    def post(self, url, data=None, timeout=None):
        self.posts.append(data)

        class R:
            def json(s):
                return {"edit": {"result": "Success", "newrevid": 99}}
        return R()


def edit(fake, **kw):
    with mock.patch.object(wiki_engine.requests, "Session", lambda: fake):
        return wiki_engine.edit_wikisource_live("bn.wikisource.org", "Page:X.pdf/1", kw.pop("level", 4), "Rev", "", kw.pop("body", "reviewer copy"),
                                                "", "s", {"access_token": "t"}, **kw)


class WikiEditSafety(Base):
    def test_a_page_edited_after_the_reviewer_opened_it_keeps_its_wiki_text(self):
        fake = FakeWiki(revid=101, level=3, text="fixed by the proofreader")
        r = edit(fake, base_revid=100)                      # the reviewer saw revision 100
        self.assertTrue(r["saved_on_wiki"] and r["wiki_text_changed"])
        sent = fake.posts[0]
        self.assertIn("fixed by the proofreader", sent["text"])
        self.assertNotIn("reviewer copy", sent["text"])
        self.assertEqual(sent["baserevid"], 101)           # an edit in between is a conflict, not an overwrite

    def test_an_unchanged_page_saves_the_reviewers_own_edit(self):
        fake = FakeWiki(revid=100, level=3, text="old")
        r = edit(fake, base_revid=100)
        self.assertTrue(r["saved_on_wiki"])
        self.assertFalse(r["wiki_text_changed"])
        self.assertIn("reviewer copy", fake.posts[0]["text"])

    def test_expect_level_skips_a_page_someone_else_already_validated(self):
        fake = FakeWiki(revid=7, level=4, text="done")
        r = edit(fake, level=1, body="", fetch_existing_if_empty=True, expect_level=3)
        self.assertFalse(r["saved_on_wiki"])
        self.assertTrue(r["skipped"])
        self.assertEqual(r["current_level"], 4)
        self.assertEqual(fake.posts, [])


class NameNormalisation(Base):
    def test_precomposed_bangla_letters_become_base_plus_nukta(self):
        for pre, base in (("\u09DF", "\u09AF"), ("\u09DC", "\u09A1"), ("\u09DD", "\u09A2")):
            self.assertEqual(wiki_engine.canonical_username(pre), base + "\u09BC")
            self.assertEqual(wiki_engine.canonical_username(pre), wiki_engine.canonical_username(base + "\u09BC"))

    def test_direction_marks_and_odd_spaces_are_dropped(self):
        self.assertEqual(wiki_engine.canonical_username("Test\u200e"), "Test")
        self.assertEqual(wiki_engine.canonical_username("A\u200fB\u00a0C"), "AB C")

    def test_lists_match_a_login_written_the_other_way(self):
        cid = self.make_contest()
        with A.app.app_context():
            c = db.session.get(Contest, cid)
            c.juries = "\u09DF\u09BE\u09B8\u09BF\u09A8"                     # typed with the single character য়
            db.session.commit()
            self.assertTrue(A.is_reviewer(c, "\u09AF\u09BC\u09BE\u09B8\u09BF\u09A8"))   # the wiki's name: য + nukta
            self.assertTrue(wiki_engine._same("Foo\u200e", "Foo"))


class BatchRevertMovesOn(Base):
    def test_failed_pages_are_passed_over_and_the_rest_are_reached(self):
        cid = self.make_contest(entries={n: ("Alice", 3, n) for n in range(1, 16)})
        with A.app.app_context():
            for p in ContestPage.query.filter_by(contest_id=cid):
                p.review_status, p.wiki_level = "rejected", 3
            db.session.commit()
        calls = []

        def fake_edit(**kw):
            calls.append(kw["page_title"])
            n = int(kw["page_title"].rsplit("/", 1)[1])
            return {"saved_on_wiki": False, "error": "protected"} if n <= 10 else {"saved_on_wiki": True, "revid": 5}
        with mock.patch.object(A, "edit_wikisource_live", fake_edit):
            first = self.c.post(f"/api/contests/{cid}/batch-revert", json={}).json
            self.assertEqual(first["reverted_on_wiki"], 0)
            self.assertEqual(first["remaining"], 5)
            second = self.c.post(f"/api/contests/{cid}/batch-revert", json={"after_id": first["next_after_id"]}).json
        self.assertEqual(second["reverted_on_wiki"], 5)
        self.assertEqual(second["remaining"], 0)
        self.assertEqual(len(set(calls)), 15)                 # nothing was tried twice
