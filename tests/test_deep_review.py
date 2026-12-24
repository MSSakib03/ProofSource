"""Second deep review: a withdrawn exclusion gives the reviewers' decisions back, a page set back after the
end stays with its proofreader, and the numbers and buttons agree with what the server will do. No network."""
import os
import re
import shutil
import subprocess
import tempfile
from datetime import timedelta

from test_app import A, Base, db, Contest, ContestPage, Hub, utcnow  # noqa: F401 (sets up the path and mocks first)
import wiki_engine as W  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))


def claim(user, when, rev, opened_by=None, reopened_by=None, in_window=True, changed=True):
    return {"proofreader": user, "proofread_time": when.isoformat(), "rev_id": rev, "in_window": in_window,
            "content_changed": changed, "reopened_by": reopened_by, "opened_by": opened_by}


class AfterTheEndTests(Base):
    """Ann proofread the page inside the contest; after the end Bob set it back to "Not proofread"."""
    def late(self, user, changed):
        t = utcnow() - timedelta(days=12)
        return W.resolve_claims([claim("Ann", t, 1, reopened_by="Bob"),
                                 claim(user, t + timedelta(days=9), 2, opened_by="Bob", in_window=False, changed=changed)], 3)

    def test_the_status_put_right_by_somebody_else_keeps_the_page(self):
        r = self.late("Cat", False)
        self.assertTrue(r["eligible"])
        self.assertEqual((r["proofreader"], r["rev_id"]), ("Ann", 1))

    def test_the_proofreader_doing_it_again_keeps_the_page(self):
        for changed in (False, True):
            r = self.late("Ann", changed)
            self.assertTrue(r["eligible"], changed)
            self.assertEqual((r["proofreader"], r["rev_id"]), ("Ann", 1))

    def test_new_text_by_somebody_else_after_the_end_earns_nobody(self):
        r = self.late("Cat", True)
        self.assertEqual((r["eligible"], r["reason"]), (False, "reverted"))

    def test_a_page_first_proofread_after_the_end_is_outside_the_dates(self):
        r = W.resolve_claims([claim("Cat", utcnow(), 2, in_window=False, changed=False)], 3)
        self.assertEqual((r["eligible"], r["reason"]), (False, "first_proofread_outside_window"))


class ExclusionTakenBackTests(Base):
    def setUp(self):
        super().setUp()
        self.cid = self.make_contest(entries={n: ("Alice", 3, n) for n in (1, 2, 3)}, max_bonus_points=5)
        self.login("Rev")
        for n, body in ((1, {"decision": "accepted", "bonus_points": 5, "jury_note": "very good"}),
                        (2, {"decision": "rejected", "jury_note": "many errors"}),
                        (3, {"decision": "needs_fix", "jury_note": "line 3"})):
            r = self.c.post(f"/api/contests/{self.cid}/jury/submit", json={"page_id": self.row(n)["id"], **body})
            self.assertTrue(r.json.get("success"), r.json)
        self.login("Admin")

    def row(self, n):
        with A.app.app_context():
            p = ContestPage.query.filter_by(contest_id=self.cid, page_number=n).first()
            return {"id": p.id, "status": p.review_status, "reason": p.revert_reason, "bonus": p.bonus_points,
                    "by": p.reviewed_by, "note": p.jury_note, "was": p.reverted_from, "level": p.wiki_level}

    def rows(self, *keys):
        return [tuple(self.row(n)[k] for k in keys) for n in (1, 2, 3)]

    def exclude(self, who):
        r = self.c.post(f"/api/contests/{self.cid}/config", json={"excluded_users": who})
        self.assertTrue(r.json.get("success"), r.json)
        self.c.post(f"/api/contests/{self.cid}/sync", json={"force": True})

    def test_the_decisions_come_back_with_the_user(self):
        before = self.rows("status", "bonus", "by", "note")
        self.assertEqual([s for s, *_ in before], ["accepted", "rejected", "needs_fix"])
        self.exclude("Alice")
        self.assertEqual(self.rows("status", "reason"), [("reverted", "excluded")] * 3)
        self.assertEqual(self.c.get(f"/api/contests/{self.cid}").json["leaderboard"], [])
        self.exclude("")
        self.assertEqual(self.rows("status", "bonus", "by", "note"), before)
        self.assertEqual(self.rows("reason", "was"), [(None, None)] * 3)
        board = self.c.get(f"/api/contests/{self.cid}").json["leaderboard"]
        self.assertEqual([(r["username"], r["points"]) for r in board], [("Alice", 8)])

    def test_a_page_set_back_meanwhile_is_reviewed_again(self):
        """Not proofread on the wiki when it was put aside: that acceptance is void, also after an exclusion."""
        with A.app.app_context():
            c = db.session.get(Contest, self.cid)
            p = ContestPage.query.filter_by(contest_id=self.cid, page_number=1).first()
            A._drop_page(c, p, "not_proofread", 1)
            db.session.commit()
        self.assertEqual((self.row(1)["reason"], self.row(1)["was"], self.row(1)["bonus"]), ("not_proofread", "accepted", 0))
        self.exclude("Alice")
        self.assertEqual((self.row(1)["reason"], self.row(1)["was"]), ("excluded", "pending_review"))
        self.exclude("")
        self.assertEqual((self.row(1)["status"], self.row(1)["by"], self.row(1)["bonus"]), ("pending_review", None, 0))

    def test_the_reason_follows_the_wiki_once_the_page_is_proofread_again(self):
        with A.app.app_context():
            c = db.session.get(Contest, self.cid)
            p = ContestPage.query.filter_by(contest_id=self.cid, page_number=1).first()
            A._drop_page(c, p, "not_proofread", 1)
            A._drop_page(c, p, "not_proofread", 2)
            self.assertEqual((p.revert_reason, p.reverted_from, p.wiki_level), ("not_proofread", "accepted", 2))
            A._drop_page(c, p, "ineligible", 3)      # proofread again, by somebody else after the end
            self.assertEqual((p.revert_reason, p.reverted_from, p.wiki_level), ("ineligible", "pending_review", 3))
            db.session.rollback()


class ReviewNumberTests(Base):
    """The number on the Review button is the number of pages its panel opens with."""
    def numbers(self, cid, user):
        self.login(user)
        s = self.c.get(f"/api/contests/{cid}").json["contest"]["my_review_stats"]
        q = self.c.get(f"/api/contests/{cid}/jury/next-page?status=pending_review&peek=1").json
        return s["waiting"], q["queue_total"], q["scope"]

    def test_equal_share_for_an_admin_who_also_reviews(self):
        cid = self.make_contest(entries={n: ("Alice", 3, n) for n in range(1, 7)}, review_assignment="equal")
        self.c.post(f"/api/contests/{cid}/sync", json={"force": True})
        for user in ("Admin", "Rev"):
            self.assertEqual(self.numbers(cid, user), (3, 3, "mine"), user)

    def test_a_reviewer_never_counts_their_own_pages(self):
        entries = {1: ("Rev", 3, 1), 2: ("Rev", 3, 2), 3: ("Alice", 3, 3), 4: ("Alice", 3, 4)}
        cid = self.make_contest(entries=entries, juries="Rev", review_assignment="equal")
        self.c.post(f"/api/contests/{cid}/sync", json={"force": True})
        self.assertEqual(self.numbers(cid, "Rev"), (2, 2, "mine"))
        cid = self.make_contest(entries=entries, slug="open")           # any reviewer takes any page
        self.assertEqual(self.numbers(cid, "Rev"), (2, 2, "all"))
        self.assertEqual(self.numbers(cid, "Admin"), (4, 4, "all"))


class RefusedButtonTests(Base):
    """Nothing is offered that the server would refuse."""
    def setUp(self):
        super().setUp()
        self.cid = self.make_contest(entries={1: ("Alice", 3, 1)})

    def set(self, **values):
        with A.app.app_context():
            c = db.session.get(Contest, self.cid)
            for k, v in values.items():
                setattr(c, k, v)
            db.session.commit()

    def test_a_closed_contest_is_reopened_before_it_is_approved(self):
        self.set(approval_status="rejected")
        self.login("Sysop")
        self.assertTrue(self.c.get(f"/api/contests/{self.cid}").json["contest"]["can_approve"])
        self.set(closed_at=utcnow())
        self.assertFalse(self.c.get(f"/api/contests/{self.cid}").json["contest"]["can_approve"])

    def test_only_an_approved_contest_can_be_closed(self):
        for status in ("pending", "rejected"):
            self.set(approval_status=status)
            r = self.c.post(f"/api/contests/{self.cid}/close", json={"closed": True})
            self.assertEqual(r.json.get("error_code"), "contest_awaiting_approval", status)
        self.set(approval_status="approved")
        self.assertTrue(self.c.post(f"/api/contests/{self.cid}/close", json={"closed": True}).json["closed"])
        self.set(approval_status="rejected")            # (rows from before this rule)
        self.assertFalse(self.c.post(f"/api/contests/{self.cid}/close", json={"closed": False}).json["closed"])

    def test_nothing_to_review_or_decide_before_approval(self):
        self.set(approval_status="pending")
        d = self.c.get(f"/api/contests/{self.cid}").json
        self.assertTrue(d["contest"]["is_jury"])
        self.assertFalse(d["can_decide_credit"])
        self.assertEqual(self.c.get(f"/api/contests/{self.cid}/jury/next-page").json.get("error_code"), "contest_awaiting_approval")
        self.set(approval_status="approved")
        self.assertTrue(self.c.get(f"/api/contests/{self.cid}").json["can_decide_credit"])
        self.assertTrue(self.c.get(f"/api/contests/{self.cid}/jury/next-page?peek=1").json["has_page"])

    def test_a_central_contest_with_a_closed_project_is_not_rejected(self):
        with A.app.app_context():
            now = utcnow()
            h = Hub(slug="hub1", title="Hub", created_by="Admin", admins="Admin", approval_status="approved",
                    start_time=now - timedelta(days=5), end_time=now + timedelta(days=5), proofread_points=3)
            db.session.add(h)
            db.session.flush()
            c = db.session.get(Contest, self.cid)
            c.hub_id, c.closed_at = h.id, now
            db.session.commit()
        self.login("Sysop")
        r = self.c.post("/api/central/hub1/approve", json={"decision": "rejected"})
        self.assertEqual((r.status_code, r.json.get("error_code")), (409, "contest_closed"))
        with A.app.app_context():
            self.assertEqual(db.session.get(Contest, self.cid).approval_status, "approved")
            self.assertEqual(Hub.query.filter_by(slug="hub1").first().approval_status, "approved")
        self.set(closed_at=None)
        self.assertTrue(self.c.post("/api/central/hub1/approve", json={"decision": "rejected"}).json["success"])


class WhoSeesWhatTests(Base):
    def test_only_the_admins_get_the_list_of_excluded_users(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1)}, excluded_users="Mallory")
        self.assertEqual(self.c.get(f"/api/contests/{cid}").json["contest"]["excluded_users"], "Mallory")
        self.login("Alice")
        self.assertEqual(self.c.get(f"/api/contests/{cid}").json["contest"]["excluded_users"], "")
        self.assertEqual(A.app.test_client().get(f"/api/contests/{cid}").json["contest"]["excluded_users"], "")

    def test_an_excluded_validator_and_a_bot_have_no_rows_of_their_own(self):
        """Their validations earn nothing on the leaderboard: their own page says the same."""
        cid = self.make_contest(entries={}, validate_points=2)

        def pages(domain, base, start, end, known_revs=None, deadline=None):
            return {n: {"page_number": n, "page_title": f"Page:{base}/{n}", "level": 4, "eligible": True, "proofreader": "Alice",
                        "validator": who, "rev_id": n, "proofread_time": start + timedelta(hours=1), "rev_latest": n + 10}
                    for n, who in ((1, "Val"), (2, "Valbot"))}, True
        A.fetch_live_book_pages_from_wiki = pages
        self.c.post(f"/api/contests/{cid}/sync", json={"force": True})

        def own(user):
            d = self.c.get(f"/api/contests/{cid}/user/{user}/pages").json
            return [(p["review_status"], p["total_points"]) for p in d["pages"]]
        self.assertEqual(own("Val"), [("validated", 2)])
        self.assertEqual(own("Valbot"), [])
        self.assertTrue(self.c.post(f"/api/contests/{cid}/config", json={"excluded_users": "Val"}).json["success"])
        self.assertEqual(own("Val"), [])


class StaleCentralFormTests(Base):
    def test_a_form_emptied_by_another_admins_change_is_told_so(self):
        self.login("MS Sakib")
        now = utcnow()
        both = [{"wiki_domain": "bn.wikisource.org"}, {"wiki_domain": "hi.wikisource.org"}]
        r = self.c.post("/api/central", json={"title": "Indic", "slug": "indic", "projects": both,
                                              "start_time": (now + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M"),
                                              "end_time": (now + timedelta(days=5)).strftime("%Y-%m-%dT%H:%M")})
        self.assertTrue(r.json["success"], r.json)
        self.assertTrue(self.c.post("/api/central/indic/config", json={"projects": both[:1]}).json["success"])    # hi removed
        r = self.c.post("/api/central/indic/config", json={"projects": both[1:], "projects_base": both})          # bn removed in an older form
        self.assertEqual(r.json.get("error_code"), "projects_changed")
        self.assertEqual(self.c.post("/api/central/indic/config", json={"projects": []}).json.get("error_code"), "projects_required")
        with A.app.app_context():
            self.assertEqual([c.wiki_domain for c in Contest.query.all()], ["bn.wikisource.org"])


class PageTests(Base):
    def test_the_scripts_of_the_page_parse(self):
        """The suite never runs the page: a slip in its JavaScript would pass every other test."""
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        with open(os.path.join(HERE, "..", "templates", "index.html"), encoding="utf-8") as f:
            html = f.read()
        scripts = [m.group(2) for m in re.finditer(r"<script(?![^>]*\bsrc=)([^>]*)>([\s\S]*?)</script>", html)
                   if "application/json" not in m.group(1)]
        self.assertTrue(scripts)
        for code in scripts:
            code = re.sub(r"\{%[\s\S]*?%\}", "", re.sub(r"\{\{[\s\S]*?\}\}", "null", code))      # (server-side placeholders)
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as f:
                f.write(code)
            try:
                r = subprocess.run([node, "--check", f.name], capture_output=True, text=True, encoding="utf-8")
            finally:
                os.unlink(f.name)
            self.assertEqual(r.returncode, 0, r.stderr[-600:])

    def test_sync_then_my_pages_waits_for_the_sync(self):
        with open(os.path.join(HERE, "..", "templates", "index.html"), encoding="utf-8") as f:
            html = f.read()
        self.assertIn("syncContestNow() { if (this.active) return this.backgroundSync(", html)
        self.assertIn("await this.syncContestNow();", html)


class WayBackTests(Base):
    def test_a_wrong_address_gets_a_page_with_a_link_home(self):
        r = self.c.get("/no/such/place?x=<script>alert(1)</script>")
        self.assertEqual((r.status_code, r.mimetype), (404, "text/html"))
        self.assertIn(b'<a href="/">Back to ProofSource</a>', r.data)
        self.assertNotIn(b"<script>", r.data)
        self.assertEqual(self.c.get("/api/no-such-thing").json["error_code"], "not_found")

    def test_the_first_visit_follows_the_browser_language(self):
        def hint(header):
            c = A.app.test_client()
            body = c.get("/", headers={"Accept-Language": header} if header else {}).get_data(as_text=True)
            return body.split('"lang_hint":')[1].split('"')[1]
        self.assertEqual(hint("bn-BD,bn;q=0.9,en;q=0.8"), "bn")
        self.assertEqual(hint("en-US,en;q=0.9,bn;q=0.8"), "en")
        self.assertEqual(hint("xx-YY,*;q=0.5"), "en")
        self.assertEqual(hint(""), "en")
        c = A.app.test_client()
        c.set_cookie("ws_lang", "hi")                  # a choice made earlier wins
        self.assertIn('"lang_hint": "hi"', c.get("/", headers={"Accept-Language": "bn"}).get_data(as_text=True).replace('":"', '": "'))


FMT = "%Y-%m-%dT%H:%M"


class SecondPassTests(Base):
    def test_before_the_start_nothing_is_submitted_and_visitors_do_not_sync(self):
        now = utcnow()
        cid = self.make_contest(entries={}, submission_mode="manual", slug="soon",
                                start_time=(now + timedelta(days=1)).strftime(FMT), end_time=(now + timedelta(days=5)).strftime(FMT))
        d = self.c.get(f"/api/contests/{cid}").json["contest"]
        self.assertEqual((d["status"], d["can_submit"], d["can_sync"]), ("upcoming", False, True))      # an admin may check the books
        self.login("Alice")
        d = self.c.get(f"/api/contests/{cid}").json["contest"]
        self.assertEqual((d["can_submit"], d["can_sync"]), (False, False))

    def test_no_sync_button_until_the_contest_is_approved(self):
        cid = self.make_contest(entries={})
        self.assertTrue(self.c.get(f"/api/contests/{cid}").json["contest"]["can_sync"])
        for state in ("pending", "rejected"):
            with A.app.app_context():
                db.session.get(Contest, cid).approval_status = state
                db.session.commit()
            d = self.c.get(f"/api/contests/{cid}").json["contest"]
            self.assertFalse(d["can_sync"], state)                  # Sync would only answer "not approved"
            self.assertTrue(self.c.post(f"/api/contests/{cid}/sync", json={"force": True}).json.get("skipped"))

    def test_the_day_of_grace_after_the_end_is_told(self):
        cid = self.make_contest(entries={}, submission_mode="manual")
        with A.app.app_context():
            c = db.session.get(Contest, cid)
            c.end_time = utcnow() - timedelta(hours=2)
            until = A.iso(A.last_moment(c.end_time) + A.SUBMIT_GRACE)
            db.session.commit()
        d = self.c.get(f"/api/contests/{cid}").json["contest"]
        self.assertEqual((d["status"], d["can_submit"], d["submit_until_iso"]), ("ended", True, until))
        cid = self.make_contest(entries={}, slug="auto")
        self.assertIsNone(self.c.get(f"/api/contests/{cid}").json["contest"]["submit_until_iso"])

    def test_a_trailing_slash_is_the_same_page(self):
        self.make_contest(entries={})
        r = self.c.get("/contest/bn/test/")
        self.assertEqual(r.status_code, 302)
        self.assertTrue(r.headers["Location"].endswith("/contest/bn/test"))
        self.assertEqual(self.c.get("/api/nothing/").json["error_code"], "not_found")
        self.assertEqual(self.c.get("/x//evil.example/").status_code, 404)        # never a redirect to "//host"

    def test_a_page_back_in_the_queue_shows_no_old_verdict(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1)})
        self.login("Rev")
        with A.app.app_context():
            pid = ContestPage.query.filter_by(contest_id=cid).first().id
        r = self.c.post(f"/api/contests/{cid}/jury/submit", json={"page_id": pid, "decision": "needs_fix", "jury_note": "line 3"})
        self.assertTrue(r.json.get("success"), r.json)
        row = self.c.get(f"/api/contests/{cid}/user/Alice/pages").json["pages"][0]
        self.assertEqual((row["review_status"], row["reviewed_by"], row["jury_note"]), ("needs_fix", "Rev", "line 3"))
        with A.app.app_context():
            db.session.get(ContestPage, pid).review_status = "pending_review"       # corrected: back to the reviewers
            db.session.commit()
        row = self.c.get(f"/api/contests/{cid}/user/Alice/pages").json["pages"][0]
        self.assertEqual((row["review_status"], row["reviewed_by"], row["jury_note"]), ("pending_review", None, None))
        page = self.c.get(f"/api/contests/{cid}/jury/next-page?peek=1").json["page"]
        self.assertEqual((page["review_status"], page["jury_note"]), ("pending_review", "line 3"))       # the panel shows it as the earlier note

    def test_equal_share_shows_what_waits_with_each_reviewer(self):
        cid = self.make_contest(entries={n: ("Alice", 3, n) for n in range(1, 7)}, review_assignment="equal")
        self.c.post(f"/api/contests/{cid}/sync", json={"force": True})
        stats = self.c.get(f"/api/contests/{cid}").json["jury_stats"]
        self.assertEqual({j["username"]: j["waiting"] for j in stats}, {"Admin": 3, "Rev": 3})
        cid = self.make_contest(entries={1: ("Alice", 3, 1)}, slug="open")
        self.assertNotIn("waiting", self.c.get(f"/api/contests/{cid}").json["jury_stats"][0])

    def test_the_page_follows_the_review(self):
        with open(os.path.join(HERE, "..", "templates", "index.html"), encoding="utf-8") as f:
            html = f.read()
        self.assertIn("active.contest.review_enabled && !active.contest.closed && active.contest.approval_status === 'approved'\" @click=\"openJuryWorkspace(null)\"", html)   # no Review on a closed or unapproved contest
        self.assertIn("active.needs_fix_alerts.length > 0 && !active.contest.closed", html)       # nor a request to fix pages
        self.assertIn("max-sm:top-16 sm:bottom-4", html)             # phones: messages never over the buttons at the bottom
        self.assertIn("dlg.failed = this.errText(r.data)", html)     # a list that did not load is not "nothing to submit"
