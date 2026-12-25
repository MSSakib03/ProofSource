"""Conflicts of interest: a reviewer never gets, sees in the queue or decides the pages of the people an admin
named for them. No network."""
from test_app import A, Base, db, Contest, ContestPage  # noqa: F401 (sets up the path and mocks first)

PAGES = {**{n: ("Sister", 3, n) for n in range(1, 7)}, **{n: ("Alice", 3, n) for n in range(7, 13)}, 13: ("Rev", 3, 13)}


class ConflictTests(Base):
    def start(self, juries="Rev, Rev2", assignment="equal", **extra):
        self.cid = self.make_contest(entries=PAGES, juries=juries, review_assignment=assignment, bulk=True, **extra)
        self.url = f"/api/contests/{self.cid}"
        self.c.post(self.url + "/sync", json={"force": True})

    def config(self, **body):
        return self.c.post(self.url + "/config", json=body).json

    def as_(self, who):
        return self.login(who, A.app.test_client())

    def given(self):
        """{proofreader: {reviewer: pages}}"""
        out = {}
        with A.app.app_context():
            for p in ContestPage.query.filter_by(contest_id=self.cid):
                d = out.setdefault(p.proofreader, {})
                d[p.assigned_to] = d.get(p.assigned_to, 0) + 1
        return out

    def pid(self, n):
        with A.app.app_context():
            return ContestPage.query.filter_by(contest_id=self.cid, page_number=n).first().id

    def test_her_pages_go_to_somebody_else_and_the_share_stays_equal(self):
        self.start()
        self.assertEqual(self.given()["Alice"], {"Rev": 6})            # without a rule he gets all of Alice's
        self.assertTrue(self.config(review_conflicts="rev > User:alice")["success"])
        self.assertEqual(self.given(), {"Alice": {"Rev2": 6}, "Rev": {"Rev2": 1}, "Sister": {"Rev": 6}})

    def test_with_the_rule_from_the_start_the_shares_are_equal(self):
        self.start(review_conflicts="Rev > Sister")
        g = self.given()
        self.assertEqual(g, {"Sister": {"Rev2": 6}, "Rev": {"Rev2": 1}, "Alice": {"Rev": 6}})

    def test_a_sync_and_a_rebalance_keep_the_rule(self):
        self.start(review_conflicts="Rev > Sister")
        self.config(juries="Rev, Rev2, Rev3")
        self.c.post(self.url + "/sync", json={"force": True})
        self.assertNotIn("Rev", self.given()["Sister"])

    def test_he_can_not_open_or_decide_them_in_any_mode(self):
        for assignment in ("equal", "open"):
            super().setUp()
            self.start(assignment=assignment, review_conflicts="Rev > Sister")
            rev, page = self.as_("Rev"), self.pid(1)
            for url, body in (("/jury/submit", {"page_id": page, "decision": "accepted"}), ("/jury/lock", {"page_id": page})):
                self.assertEqual(rev.post(self.url + url, json=body).json.get("error_code"), "conflict_review")
            self.assertFalse(rev.get(f"{self.url}/jury/next-page?page_id={page}").json["has_page"])
            d = rev.get(f"{self.url}/jury/next-page?status=all").json
            self.assertEqual((d["queue_total"], d["my_stats"]["waiting"]), (6, 6))
            self.assertEqual({p["proofreader"] for p in rev.get(self.url + "/bulk/candidates").json["pages"]}, {"Alice"})
            r = rev.post(self.url + "/bulk/review", json={"page_ids": [page], "decision": "accepted"}).json
            self.assertEqual((r["done"], r["failed"][0]["error_code"]), ([], "conflict_review"))

    def test_an_admin_with_a_conflict_is_held_to_it(self):
        self.start(review_conflicts="Admin > Sister")
        r = self.c.post(self.url + "/jury/submit", json={"page_id": self.pid(1), "decision": "accepted"})
        self.assertEqual(r.json.get("error_code"), "conflict_review")
        self.assertTrue(self.c.post(self.url + "/jury/submit", json={"page_id": self.pid(7), "decision": "accepted"}).json["success"])

    def test_it_holds_both_ways(self):
        self.start(juries="Rev, Sister, Rev2", review_conflicts="Sister > Rev")
        g = self.given()
        self.assertEqual((g["Sister"], g["Rev"]), ({"Rev2": 6}, {"Rev2": 1}))

    def test_pages_nobody_may_take_wait_and_the_admin_is_told(self):
        self.start(juries="Rev", review_conflicts="Rev > Sister")
        self.assertEqual(self.given(), {"Sister": {None: 6}, "Rev": {None: 1}, "Alice": {"Rev": 6}})
        self.assertEqual(self.c.get(self.url).json["contest"]["unassigned_pages"], 7)
        self.config(review_conflicts="")
        self.assertEqual(self.given()["Sister"], {"Rev": 6})

    def test_only_admins_see_the_list(self):
        self.start(review_conflicts="Rev > Sister")
        self.assertEqual(self.c.get(self.url).json["contest"]["review_conflicts"], "Rev > Sister")
        for client in (self.as_("Rev"), A.app.test_client()):
            self.assertNotIn("Rev > Sister", client.get(self.url).get_data(as_text=True))

    def test_what_can_not_be_used_is_refused_and_changes_nothing(self):
        self.start(review_conflicts="Rev > Sister")
        for bad in ("Rev >", "> Sister", "Rev", "Rev > A > B", "Rev, Rev2 > A", "Rev > " + "x" * 70000):
            self.assertEqual(self.config(review_conflicts=bad).get("error_code"), "invalid_conflicts", bad[:20])
        self.assertEqual(self.c.get(self.url).json["contest"]["review_conflicts"], "Rev > Sister")
        self.config(review_conflicts="Rev > Sister, sister , Rev\n\nrev > Ben")
        self.assertEqual(self.c.get(self.url).json["contest"]["review_conflicts"], "Rev > Sister, Ben")

    def test_a_renamed_account_and_a_backup_keep_the_rule(self):
        self.start(review_conflicts="Rev > Sister")
        backup = self.c.get(self.url + "/backup.json").get_data()
        with A.app.app_context():
            A.apply_user_rename("bn.wikisource.org", "Sister", "Didi")
            db.session.commit()
            self.assertEqual(db.session.get(Contest, self.cid).review_conflicts, "Rev > Didi")
        import json
        self.config(review_conflicts="")
        r = self.c.post(self.url + "/restore", json={"backup": json.loads(backup), "confirm": True})
        if not r.json.get("success"):
            r = self.c.post(self.url + "/restore", data=backup, content_type="application/json")
        self.assertTrue(r.json.get("success"), r.json)
        with A.app.app_context():
            self.assertEqual(db.session.get(Contest, self.cid).review_conflicts, "Rev > Sister")
        self.assertNotIn("Rev", self.given()["Sister"])

    def test_a_dispute_is_not_decided_by_somebody_with_a_conflict(self):
        self.start(review_conflicts="Rev > Sister")
        import json
        with A.app.app_context():
            p = ContestPage.query.filter_by(contest_id=self.cid, page_number=7).first()
            p.review_status = "held"
            p.credit_dispute = json.dumps({"key": "k", "first": {"user": "Alice", "rev": 1}, "second": {"user": "Sister", "rev": 2}})
            db.session.commit()
        url = f"{self.url}/pages/{self.pid(7)}/credit-decision"
        self.assertEqual(self.as_("Rev").post(url, json={"choice": "first"}).json.get("error_code"), "conflict_review")
        self.assertTrue(self.as_("Rev2").post(url, json={"choice": "first"}).json.get("success"))
