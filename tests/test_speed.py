"""Fast loading: small page, cached files, compression, first data without extra requests."""
import gzip
import re
import unittest
from unittest import mock

from test_app import A, Base
import wiki_engine

GZ = {"Accept-Encoding": "gzip"}


class PageDeliveryTests(Base):
    def test_every_file_of_the_page_is_cached_until_it_changes(self):
        self.c.set_cookie("ws_lang", "bn")
        html = self.c.get("/").data.decode()
        urls = re.findall(r'(?:src|href)="(/(?:static|i18n|ui\.js|ui/)[^"]*)"', html)
        self.assertGreaterEqual(len(urls), 7)
        for u in urls:
            r = self.c.get(u, headers=GZ)
            self.assertEqual(r.status_code, 200, u)
            self.assertIn("immutable", r.headers["Cache-Control"], u)

    def test_a_wrong_version_is_not_kept(self):
        for u in ("/ui.js?v=old", "/i18n/bn.js?v=old", "/static/css/app.css?v=old", "/static/css/app.css"):
            self.assertNotIn("immutable", self.c.get(u).headers["Cache-Control"], u)

    def test_the_page_is_never_shared_or_kept(self):
        self.assertEqual(self.c.get("/").headers["Cache-Control"], "private, no-cache")

    def test_ui_script_holds_the_whole_template(self):
        with open(A.app.root_path + "/templates/index.html", encoding="utf-8") as f:
            src = f.read()
        js = self.c.get("/ui.js").data.decode()
        self.assertTrue(js.startswith("window.PS_TEMPLATE = "))
        self.assertIn(".mount('#app')", js)
        self.assertNotIn("{%", js)
        self.assertNotIn("{%", self.c.get("/").data.decode())
        parts = [self.c.get(f"/ui/{n}.js").data.decode() for n in A.UI_PARTS]
        self.assertGreater(len(js) + sum(map(len, parts)), len(src) * 0.95)
        self.assertNotIn("part:", js + "".join(parts))

    def test_each_screen_is_its_own_file_and_only_the_first_one_is_in_the_page(self):
        self.make_contest(slug="quick")
        self.login("Admin")
        for url, name in (("/", "home"), ("/contest/bn/quick", "contest"), ("/contest/bn/quick/me", "contest"), ("/central/none", "central")):
            html = self.c.get(url).data.decode()
            self.assertEqual(re.findall(r'src="/ui/(\w+)\.js', html), [name], url)
            self.assertEqual("dompurify" in html.split("</head>")[0].split("window.PS_INITIAL")[1].split("</script>", 1)[1], name != "home", url)
        for name in A.UI_PARTS:
            r = self.c.get(f"/ui/{name}.js?v={A.UI_VERSION}")
            self.assertIn("immutable", r.headers["Cache-Control"])
            self.assertIn(A.UI_VERSION, r.data.decode()[:120])
            self.assertNotIn("immutable", self.c.get(f"/ui/{name}.js?v=old").headers["Cache-Control"])
        self.assertEqual(self.c.get("/ui/none.js").status_code, 404)

    def test_every_screen_has_a_file(self):
        with open(A.app.root_path + "/templates/index.html", encoding="utf-8") as f:
            src = f.read()
        views = re.search(r"const PART_OF_VIEW = \{(.*?)\};", src, re.S).group(1)
        self.assertLessEqual(set(re.findall(r": '(\w+)'", views)), set(A.UI_PARTS))
        for v in set(re.findall(r"this\.view = '(\w+)'", src)):
            self.assertIn(v + ":", views)

    def test_a_broken_part_mark_stops_the_start(self):
        with open(A.app.root_path + "/templates/index.html", encoding="utf-8") as f:
            src = f.read()
        with self.assertRaises(RuntimeError):
            A._split_page(src.replace("<!-- /part:trash", "").replace("<!-- /part:jury -->", ""))

    def test_compression_keeps_the_content(self):
        for u in ("/", "/ui.js", "/static/css/app.css", "/static/vendor/vue-3.4.21.global.prod.js", "/i18n/bn.json"):
            plain, packed = self.c.get(u), self.c.get(u, headers=GZ)
            self.assertNotIn("Content-Encoding", plain.headers, u)
            self.assertEqual(packed.headers["Content-Encoding"], "gzip", u)
            self.assertIn("Accept-Encoding", packed.headers["Vary"], u)
            self.assertEqual(int(packed.headers["Content-Length"]), len(packed.data), u)
            body = gzip.decompress(packed.data)
            if u != "/":        # the page has a new nonce every time
                self.assertEqual(body, plain.data, u)
            self.assertLess(len(packed.data), len(plain.data) / 1.9, u)

    def test_unchanged_static_file_still_answers_304(self):
        first = self.c.get("/static/css/app.css", headers=GZ)
        r = self.c.get("/static/css/app.css", headers={**GZ, "If-None-Match": first.headers["ETag"]})
        self.assertEqual((r.status_code, r.data), (304, b""))

    def test_page_names_the_session_and_its_first_request(self):
        cid = self.make_contest(slug="quick")
        self.login("Admin")
        html = self.c.get("/contest/bn/quick").data.decode()
        self.assertIn('"current_user": "Admin"', html)
        self.assertIn(f'"first_data": "/api/contests/{cid}"', html)
        self.assertIn('"first_data": "/api/contests"', self.c.get("/").data.decode())
        self.assertIn('"first_data": "/api/central/none"', self.c.get("/central/none").data.decode())
        self.assertIn('"current_user": null', A.app.test_client().get("/").data.decode())


class BotCheckTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(wiki_engine.BOT_CACHE.clear)
        self.addCleanup(wiki_engine._BOT_FAILED_AT.clear)
        wiki_engine.BOT_CACHE.clear()

    def test_a_failing_wiki_is_not_asked_on_every_view(self):
        with mock.patch.object(wiki_engine.requests, "get", side_effect=OSError) as get:
            for _ in range(3):
                self.assertEqual(wiki_engine.identify_bot_users("bn.wikisource.org", ["A"]), set())
            self.assertEqual(get.call_count, 1)
            with self.assertRaises(wiki_engine.BotCheckFailed):      # a sync always asks
                wiki_engine.identify_bot_users("bn.wikisource.org", ["A"], strict=True)
            self.assertEqual(get.call_count, 2)

    def test_names_the_wiki_does_not_return_are_remembered(self):
        reply = mock.Mock(json=lambda: {"query": {"users": [{"name": "Robo", "groups": ["bot"]}]}})
        with mock.patch.object(wiki_engine.requests, "get", return_value=reply) as get:
            for _ in range(2):
                self.assertEqual(wiki_engine.identify_bot_users("bn.wikisource.org", ["Robo", "odd_name"]), {"robo"})
            self.assertEqual(get.call_count, 1)


if __name__ == "__main__":
    unittest.main()
