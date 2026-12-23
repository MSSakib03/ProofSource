"""Translations: both languages complete and consistent, and delivered to the page."""
import json
import os
import re
import tempfile
import unittest

import i18n_tools
from test_app import A, Base


class TranslationFilesTests(unittest.TestCase):
    def test_translations_are_consistent(self):
        self.assertEqual(i18n_tools.problems(), [])

    def test_every_language_has_the_same_keys(self):
        tr = i18n_tools.load_translations()
        for code, table in tr.items():
            self.assertEqual(set(tr["en"]), set(table), code)
        self.assertGreater(len(tr["en"]), 500)

    def test_the_language_list_matches_the_files(self):
        tr = i18n_tools.load_translations()
        listed = [c for c, *_ in i18n_tools.LANGUAGES]
        self.assertEqual(sorted(listed), sorted(tr))             # no file without a menu entry, no entry without a file
        self.assertEqual(listed[:2], ["en", "bn"])               # English, then Bangla, then alphabetical by English name
        rest = [e for c, _n, e, _d in i18n_tools.LANGUAGES[2:]]
        self.assertEqual(rest, sorted(rest))

    def test_right_to_left_languages_are_marked(self):
        rtl = {c for c, _n, _e, d in i18n_tools.LANGUAGES if d == "rtl"}
        self.assertEqual(rtl, {"ar", "fa", "he", "ur"})

    def test_the_checker_really_catches_problems(self):
        tr = {"en": {"a": "Hello {n}", "b": "x", "err_server_error": "e"}, "bn": {"a": "হ্যালো", "c": "y", "b": " "}}
        found = " | ".join(i18n_tools.problems(tr))
        self.assertIn("missing key", found)                      # bn lacks err_server_error
        self.assertIn("'c' does not exist in en.json", found)
        self.assertIn("different placeholders", found)           # {n} lost in bn
        self.assertIn("'b' is empty", found)

    def test_a_missing_reference_language_is_an_error(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "bn.json"), "w", encoding="utf-8") as f:
                json.dump({"a": "b"}, f)
            with self.assertRaises(RuntimeError):
                i18n_tools.load_translations(d)

    def test_every_error_code_the_server_sends_has_a_message(self):
        ref = i18n_tools.load_translations()["en"]
        missing = [c for c in i18n_tools.error_codes_of_server() if "err_" + c not in ref]
        self.assertEqual(missing, [])


class DeliveryTests(Base):
    def _page_strings(self, cookie=None):
        """The string tables the page loads: {language: table}, and their raw text."""
        if cookie:
            self.c.set_cookie("ws_lang", cookie)
        html = self.c.get("/").data.decode()
        out, raw = {}, ""
        for url in re.findall(r'<script defer src="(/i18n/[^"]+)"', html):
            r = self.c.get(url)
            self.assertEqual(r.status_code, 200)
            self.assertIn("immutable", r.headers["Cache-Control"])
            m = re.fullmatch(r'\(window\.PS_I18N = .*?\)\["(\w+)"\] = (\{.*\});\n', r.data.decode(), re.S)
            self.assertIsNotNone(m)
            out[m.group(1)] = json.loads(m.group(2))
            raw += m.group(2)
        return out, raw

    def test_the_page_carries_english_and_the_visitors_language_only(self):
        tr, _raw = self._page_strings()
        self.assertEqual(set(tr), {"en"})
        self.assertEqual(tr["en"], A.TRANSLATIONS["en"])
        tr, raw = self._page_strings("bn")
        self.assertEqual(set(tr), {"en", "bn"})
        self.assertIn("প্রতিযোগিতা", raw)                          # Bangla is not \u-escaped
        self.assertEqual(tr["bn"], A.TRANSLATIONS["bn"])
        tr, _raw = self._page_strings("not-a-language")
        self.assertEqual(set(tr), {"en"})

    def test_the_page_lists_the_languages(self):
        html = self.c.get("/").data.decode()
        self.assertIn('"languages"', html)
        self.assertIn('"i18n_version"', html)

    def test_other_languages_are_fetched_on_demand(self):
        r = self.c.get("/i18n/bn.json?v=" + A.TRANSLATIONS_VERSION)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json(), A.TRANSLATIONS["bn"])
        self.assertIn("immutable", r.headers["Cache-Control"])
        self.assertEqual(self.c.get("/i18n/xx.json").status_code, 404)
        self.assertEqual(self.c.get("/i18n/xx.js").status_code, 404)
        self.assertEqual(self.c.get("/i18n/..%2Fapp.json").status_code, 404)

    def test_the_template_no_longer_embeds_the_strings(self):
        with open(i18n_tools.TEMPLATE, encoding="utf-8") as f:
            self.assertIn("const I18N = window.PS_I18N", f.read())

    def test_page_is_not_larger_than_before_the_move(self):
        # was 355 KB with the table inside the template; +2 KB for the Validated leaderboard column,
        # +1 KB for the re-proofread credit notes (en + bn), +5.5 KB for closing a contest (en + bn),
        # +4.5 KB for the navigation/bulk-review race guards, dialog focus and the bounded cache,
        # +2 KB for the end-date warnings and the "outside the contest dates" reason (en + bn),
        # +7 KB for the "Awaiting decision" tab (self-reopened pages) and its texts (en + bn)
        # +1 KB for the audit-trail texts of ten more actions (en + bn)
        # +1.5 KB for the warning when the start of a running contest moves (en + bn)
        # +8 KB for dialog focus handling, field names, the unsaved-form warning and their texts (en + bn)
        # Now the page itself is small; the template and the code (/ui.js) are cached by the browser.
        self.assertLess(len(self.c.get("/").data), 12_000)
        self.assertLess(len(self.c.get("/ui.js").data), 400_000)
