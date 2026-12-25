"""Third deep review: a rejected contest is "not found" on every one of its routes for whoever cannot see it,
nothing is written on a wiki for a contest that is not approved, the rules of a contest go on holding for the
pages of a book that was removed with its points kept, and a rejected central contest and its projects are
seen by the same people. No network."""
from datetime import timedelta

from test_app import A, Base, db, live, Contest, ContestPage, utcnow  # noqa: F401 (sets up the path and mocks first)
from models import IndexBook

FMT = "%Y-%m-%dT%H:%M"


def contest_routes():
    """Every route of one contest, with the methods it takes."""
    out = []
    for rule in A.app.url_map.iter_rules():
        if rule.rule.startswith("/api/contests/<int:cid>"):
            for m in sorted(rule.methods - {"HEAD", "OPTIONS"}):
                out.append((m, rule.rule))
    return sorted(out)


def url_of(rule, cid):
    return (rule.replace("<int:cid>", str(cid)).replace("<int:bid>", "1").replace("<int:pid>", "1")
            .replace("<path:username>", "Alice"))


class RejectedContestTests(Base):
    """Rejected: it exists for its admins and for those who can approve it, and for nobody else, anywhere."""
    def setUp(self):
        super().setUp()
        self.cid = self.make_contest(entries={1: ("Alice", 3, 1)}, juries="Rev", submission_mode="enroll")
        self.c.post(f"/api/contests/{self.cid}/sync", json={"force": True})
        with A.app.app_context():
            db.session.get(Contest, self.cid).approval_status = "rejected"
            db.session.commit()

    def test_every_route_says_not_found_to_those_who_cannot_see_it(self):
        routes = contest_routes()
        self.assertGreater(len(routes), 25)
        for who in (None, "Zed", "Alice", "Rev"):       # a visitor, a stranger, a participant, a reviewer
            client = A.app.test_client()
            if who:
                self.login(who, client)
            for method, rule in routes:
                r = client.open(url_of(rule, self.cid), method=method, json={} if method != "GET" else None)
                self.assertEqual(r.status_code, 404, (who, method, rule, r.status_code, r.get_data(as_text=True)[:120]))

    def test_its_admins_and_the_approvers_still_have_it(self):
        for who in ("Admin", "Sysop", "MS Sakib"):
            client = self.login(who, A.app.test_client())
            self.assertEqual(client.get(f"/api/contests/{self.cid}").status_code, 200, who)
        admin = self.login("Admin", A.app.test_client())
        self.assertEqual(admin.get(f"/api/contests/{self.cid}/audit").status_code, 200)
        self.assertEqual(admin.get(f"/api/contests/{self.cid}/backup.json").status_code, 200)

    def test_the_list_and_the_address_agree(self):
        for who, seen in ((None, False), ("Rev", False), ("Admin", True), ("Sysop", True)):
            client = A.app.test_client()
            if who:
                self.login(who, client)
            listed = any(c["id"] == self.cid for c in client.get("/api/contests").json["contests"])
            self.assertEqual(listed, seen, who)
            self.assertEqual(client.get("/api/contests/by-slug/bn/test").status_code == 200, seen, who)


class NothingOnTheWikiBeforeApprovalTests(Base):
    """A talk-page message and "set the rejected pages back" both edit the wiki: only for an approved contest."""
    def setUp(self):
        super().setUp()
        self.cid = self.make_contest(entries={1: ("Alice", 3, 1), 2: ("Alice", 3, 2)}, reject_action="hold_batch")
        self.c.post(f"/api/contests/{self.cid}/sync", json={"force": True})
        with A.app.app_context():
            ids = {p.page_number: p.id for p in ContestPage.query.filter_by(contest_id=self.cid)}
        self.login("Rev")
        for n in (1, 2):
            r = self.c.post(f"/api/contests/{self.cid}/jury/submit", json={"page_id": ids[n], "decision": "rejected", "jury_note": "x"})
            self.assertTrue(r.json.get("success"), r.json)
        self.login("Admin")
        self.edits, self.talks = [], []
        self._edit, self._talk = A.edit_wikisource_live, A.post_talk_message
        A.edit_wikisource_live = lambda **k: self.edits.append(k) or {"saved_on_wiki": True, "revid": 9, "user": k.get("username"), "level": k.get("level")}
        A.post_talk_message = lambda *a, **k: self.talks.append(a) or {"saved_on_wiki": True, "revid": 10}

    def tearDown(self):
        A.edit_wikisource_live, A.post_talk_message = self._edit, self._talk
        super().tearDown()

    def set_status(self, status):
        with A.app.app_context():
            db.session.get(Contest, self.cid).approval_status = status
            db.session.commit()

    def test_no_message_and_no_set_back_while_it_waits_or_is_rejected(self):
        for status in ("pending", "rejected"):
            self.set_status(status)
            r = self.c.post(f"/api/contests/{self.cid}/user/Alice/notice", json={"subject": "Pages", "text": "Please look at these pages."})
            self.assertEqual(r.json.get("error_code"), "contest_awaiting_approval", (status, r.json))
            r = self.c.get(f"/api/contests/{self.cid}/user/Alice/notice")
            self.assertEqual(r.json.get("error_code"), "contest_awaiting_approval", (status, r.json))
            r = self.c.post(f"/api/contests/{self.cid}/batch-revert", json={})
            self.assertEqual(r.json.get("error_code"), "contest_awaiting_approval", (status, r.json))
        self.assertEqual((self.edits, self.talks), ([], []))

    def test_an_approved_contest_sends_the_message(self):
        draft = self.c.get(f"/api/contests/{self.cid}/user/Alice/notice").json
        self.assertEqual(len(draft["page_ids"]), 2, draft)
        r = self.c.post(f"/api/contests/{self.cid}/user/Alice/notice",
                        json={"subject": draft["subject"], "text": draft["text"], "page_ids": draft["page_ids"]})
        self.assertTrue(r.json.get("success"), r.json)
        self.assertEqual((len(self.talks), r.json.get("sent")), (1, 2))

    def test_an_approved_contest_sets_them_back(self):
        r = self.c.post(f"/api/contests/{self.cid}/batch-revert", json={})
        self.assertTrue(r.json.get("success"), r.json)
        self.assertEqual(sorted(e["page_title"] for e in self.edits), ["Page:Book.pdf/1", "Page:Book.pdf/2"])


class KeptBookTests(Base):
    """A book removed with its points kept is not read from the wiki any more; the rules of the contest still
    hold for its pages, and what a rule puts aside comes back, as it was, when the rule is taken back."""
    def setUp(self):
        super().setUp()
        self.cid = self.make_contest(entries={1: ("Alice", 3, 1), 2: ("Alice", 3, 2), 3: ("Bob", 3, 3)}, max_bonus_points=5)
        self.c.post(f"/api/contests/{self.cid}/sync", json={"force": True})
        self.login("Rev")
        for n, body in ((1, {"decision": "accepted", "bonus_points": 5, "jury_note": "very good"}),
                        (2, {"decision": "needs_fix", "jury_note": "line 3"})):
            r = self.c.post(f"/api/contests/{self.cid}/jury/submit", json={"page_id": self.row(n)["id"], **body})
            self.assertTrue(r.json.get("success"), r.json)
        self.login("Admin")
        with A.app.app_context():
            self.bid = IndexBook.query.filter_by(contest_id=self.cid).first().id
            self.start = db.session.get(Contest, self.cid).start_time
        r = self.c.post(f"/api/contests/{self.cid}/books/{self.bid}/remove", json={"mode": "keep_points"})
        self.assertTrue(r.json.get("success"), r.json)
        self.before = self.rows("status", "bonus", "by", "note")
        self.assertEqual([x[0] for x in self.before], ["accepted", "needs_fix", "pending_review"])

    def row(self, n):
        with A.app.app_context():
            p = ContestPage.query.filter_by(contest_id=self.cid, page_number=n).first()
            return {"id": p.id, "status": p.review_status, "reason": p.revert_reason, "bonus": p.bonus_points,
                    "by": p.reviewed_by, "note": p.jury_note, "was": p.reverted_from, "points": p.base_points}

    def rows(self, *keys):
        return [tuple(self.row(n)[k] for k in keys) for n in (1, 2, 3)]

    def config(self, **body):
        r = self.c.post(f"/api/contests/{self.cid}/config", json=body)
        self.assertTrue(r.json.get("success"), r.json)
        self.c.post(f"/api/contests/{self.cid}/sync", json={"force": True})

    def numbers_agree(self):
        d = self.c.get(f"/api/contests/{self.cid}").json
        self.assertEqual(d["stats"]["listed_pages"], sum(r["submitted"] for r in d["leaderboard"]), d["stats"])
        return d

    def test_an_excluded_user_has_no_page_left_in_it(self):
        self.config(excluded_users="Alice")
        self.assertEqual(self.rows("status", "reason", "was"), [("reverted", "excluded", "accepted"), ("reverted", "excluded", "needs_fix"),
                                                               ("pending_review", None, None)])
        d = self.numbers_agree()
        self.assertEqual([r["username"] for r in d["leaderboard"]], ["Bob"])
        self.assertEqual(d["stats"]["listed_pages"], 1)

    def test_the_pages_return_with_their_decisions_when_the_exclusion_is_taken_back(self):
        self.config(excluded_users="Alice")
        self.config(excluded_users="")
        self.assertEqual(self.rows("status", "bonus", "by", "note"), self.before)
        self.assertEqual(self.rows("reason", "was"), [(None, None)] * 3)
        d = self.numbers_agree()
        self.assertEqual({r["username"]: r["points"] for r in d["leaderboard"]}, {"Alice": 8, "Bob": 0})

    def test_a_page_excluded_in_the_removed_book_is_put_aside_and_comes_back(self):
        r = self.c.post(f"/api/contests/{self.cid}/books/{self.bid}/update", json={"excluded_pages": "1"})
        self.assertTrue(r.json.get("success"), r.json)
        self.assertEqual(self.rows("status", "reason"), [("reverted", "excluded"), ("needs_fix", None), ("pending_review", None)])
        self.numbers_agree()
        r = self.c.post(f"/api/contests/{self.cid}/books/{self.bid}/update", json={"excluded_pages": ""})
        self.assertTrue(r.json.get("success"), r.json)
        self.assertEqual(self.rows("status", "bonus", "by", "note"), self.before)

    def test_pages_outside_the_new_dates_are_put_aside_and_come_back(self):
        # (the pages were proofread one hour after the start)
        self.config(start_time=(self.start + timedelta(days=1)).strftime(FMT), confirm_start_change=True)
        self.assertEqual(self.rows("status", "reason"), [("reverted", "outside_window")] * 3)
        d = self.numbers_agree()
        self.assertEqual(d["stats"]["listed_pages"], 0)
        self.config(start_time=self.start.strftime(FMT), confirm_start_change=True)
        self.assertEqual(self.rows("status", "bonus", "by", "note"), self.before)

    def test_one_rule_taken_back_while_the_other_holds_keeps_the_page_aside(self):
        self.config(excluded_users="Alice")
        self.c.post(f"/api/contests/{self.cid}/books/{self.bid}/update", json={"excluded_pages": "1"})
        self.config(excluded_users="")
        self.assertEqual(self.rows("status", "reason"), [("reverted", "excluded"), ("needs_fix", None), ("pending_review", None)])

    def test_nothing_changes_when_no_rule_changes(self):
        for _ in range(2):
            self.c.post(f"/api/contests/{self.cid}/sync", json={"force": True})
        self.assertEqual(self.rows("status", "bonus", "by", "note"), self.before)
        with A.app.app_context():
            self.assertEqual(A.AuditLog.query.filter_by(contest_id=self.cid, action="page_reverted").count(), 0)


class KeptBookBelowProofreadTests(Base):
    def test_a_page_that_was_set_back_on_the_wiki_does_not_return(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1), 2: ("Alice", 3, 2)})
        sync = lambda: self.c.post(f"/api/contests/{cid}/sync", json={"force": True})
        sync()
        A.fetch_live_book_pages_from_wiki = live({1: ("Alice", 1, 9), 2: ("Alice", 3, 2)})      # page 1 set back on the wiki
        sync()
        self.assertTrue(self.c.post(f"/api/contests/{cid}/config", json={"excluded_users": "Alice"}).json["success"])
        sync()
        with A.app.app_context():
            bid = IndexBook.query.filter_by(contest_id=cid).first().id
            self.assertEqual([(p.review_status, p.revert_reason, p.wiki_level) for p in ContestPage.query.filter_by(contest_id=cid).order_by(ContestPage.page_number)],
                             [("reverted", "excluded", 1), ("reverted", "excluded", 3)])
        self.assertTrue(self.c.post(f"/api/contests/{cid}/books/{bid}/remove", json={"mode": "keep_points"}).json["success"])
        self.assertTrue(self.c.post(f"/api/contests/{cid}/config", json={"excluded_users": ""}).json["success"])
        sync()
        with A.app.app_context():
            self.assertEqual([p.review_status for p in ContestPage.query.filter_by(contest_id=cid).order_by(ContestPage.page_number)],
                             ["reverted", "pending_review"])


class OwnPageIsNotAssignedTests(Base):
    """Equal share: a page is never given to its own proofreader, who may not review it."""
    def setUp(self):
        super().setUp()
        self.cid = self.make_contest(entries={1: ("Rev", 3, 1), 2: ("Rev", 3, 2), 3: ("Alice", 3, 3)},
                                     juries="Rev", review_assignment="equal")
        self.c.post(f"/api/contests/{self.cid}/sync", json={"force": True})

    def given(self):
        with A.app.app_context():
            return [p.assigned_to for p in ContestPage.query.filter_by(contest_id=self.cid).order_by(ContestPage.page_number)]

    def test_the_only_reviewer_is_not_given_their_own_pages(self):
        self.assertEqual(self.given(), [None, None, "Rev"])
        stats = {j["username"]: j["waiting"] for j in self.c.get(f"/api/contests/{self.cid}").json["jury_stats"]}
        self.assertEqual(stats, {"Rev": 1})
        rev = self.login("Rev", A.app.test_client())
        mine = rev.get(f"/api/contests/{self.cid}/jury/next-page").json["my_stats"]
        self.assertEqual((mine["assigned_pending"], mine["waiting"]), (1, 1))

    def test_an_admin_can_still_review_them_and_a_new_reviewer_gets_them(self):
        with A.app.app_context():
            first = ContestPage.query.filter_by(contest_id=self.cid, page_number=1).first().id
        r = self.c.post(f"/api/contests/{self.cid}/jury/submit", json={"page_id": first, "decision": "accepted"})
        self.assertTrue(r.json.get("success"), r.json)
        self.assertTrue(self.c.post(f"/api/contests/{self.cid}/config", json={"juries": "Rev, Rev2"}).json["success"])
        given = self.given()
        self.assertEqual(given[1], "Rev2")
        self.assertNotIn(None, given[1:])

    def test_pages_given_to_their_proofreader_before_are_taken_back(self):
        with A.app.app_context():
            ContestPage.query.filter_by(contest_id=self.cid, page_number=1).update({"assigned_to": "Rev"})
            db.session.commit()
        self.c.post(f"/api/contests/{self.cid}/sync", json={"force": True})
        self.assertEqual(self.given(), [None, None, "Rev"])


class RejectedAndSetBackTests(Base):
    def test_a_page_set_back_by_its_rejection_keeps_no_validator(self):
        """As a full read of the wiki finds: the page is "Not proofread" now, nobody has validated it."""
        cid = self.make_contest(entries={1: ("Alice", 3, 1)}, reject_action="instant_revert", validate_points=2)
        self.c.post(f"/api/contests/{cid}/sync", json={"force": True})
        with A.app.app_context():
            p = ContestPage.query.filter_by(contest_id=cid).first()
            p.validator, p.wiki_level, pid = "Val", 4, p.id
            db.session.commit()
        self.assertEqual(self.c.get(f"/api/contests/{cid}").json["stats"]["validated_pages"], 1)
        self.login("Rev")
        r = self.c.post(f"/api/contests/{cid}/jury/submit", json={"page_id": pid, "decision": "rejected", "jury_note": "x"})
        self.assertTrue(r.json.get("success"), r.json)
        with A.app.app_context():
            p = db.session.get(ContestPage, pid)
            self.assertEqual((p.review_status, p.wiki_level, p.validator), ("rejected", 1, None))
        self.assertEqual(self.c.get(f"/api/contests/{cid}").json["stats"]["validated_pages"], 0)


class RejectedCentralTests(Base):
    """A rejected central contest and its projects are seen by the same people: the admins of the central
    contest, the admins of its projects, and those who can approve it."""
    def setUp(self):
        super().setUp()
        self.login("Org")
        now = utcnow()
        r = self.c.post("/api/central", json={
            "title": "Indic", "slug": "indic", "admins": "CoC", "proofread_points": 3,
            "projects": [{"wiki_domain": "bn.wikisource.org", "admins": "PA"}, {"wiki_domain": "hi.wikisource.org", "admins": "PB"}],
            "start_time": (now + timedelta(days=1)).strftime(FMT), "end_time": (now + timedelta(days=5)).strftime(FMT)})
        self.assertTrue(r.json["success"], r.json)
        with A.app.app_context():
            self.kids = [c.id for c in Contest.query.order_by(Contest.id)]
        self.assertEqual(len(self.kids), 2)
        boss = self.login("Sysop", A.app.test_client())
        self.assertTrue(boss.post("/api/central/indic/approve", json={"decision": "rejected"}).json["success"])

    def seen_by(self, who):
        client = A.app.test_client()
        if who:
            self.login(who, client)
        return [client.get("/api/central/indic").status_code] + [client.get(f"/api/contests/{k}").status_code for k in self.kids]

    def test_everybody_who_has_a_part_in_it_sees_all_of_it(self):
        for who in ("Org", "CoC", "PA", "PB", "Sysop", "MS Sakib"):
            self.assertEqual(self.seen_by(who), [200, 200, 200], who)

    def test_nobody_else_sees_any_of_it(self):
        for who in (None, "Zed"):
            self.assertEqual(self.seen_by(who), [404, 404, 404], who)

    def test_the_home_list_shows_the_same(self):
        for who, seen in (("Org", True), ("CoC", True), ("PA", True), ("PB", True), ("Sysop", True), (None, False), ("Zed", False)):
            client = A.app.test_client()
            if who:
                self.login(who, client)
            d = client.get("/api/contests").json
            self.assertEqual(sorted(c["id"] for c in d["contests"]), self.kids if seen else [], who)
            self.assertEqual([h["slug"] for h in d["centrals"]], ["indic"] if seen else [], who)

    def test_seeing_is_not_managing(self):
        pb = self.login("PB", A.app.test_client())
        r = pb.post(f"/api/contests/{self.kids[0]}/config", json={"description": "x"})     # PB is the admin of the other project
        self.assertEqual(r.status_code, 403, r.json)
        coc = self.login("CoC", A.app.test_client())
        self.assertEqual(coc.get(f"/api/contests/{self.kids[0]}/backup.json").status_code, 403)
