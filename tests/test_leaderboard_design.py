"""Appearance: tool-wide defaults, designs open to visitors, and a contest's own leaderboard design (tool admins only)."""
import json
import os
import re
import unittest

from test_app import A, Base  # sets up the path first
from models import AuditLog, ToolSetting, db

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOL = "/api/admin/appearance"


class LeaderboardDesignTests(Base):
    def setUp(self):
        super().setUp()
        A.invalidate_tool_admin_cache()
        with A.app.app_context():
            ToolSetting.query.delete()
            db.session.commit()
        self.cid = self.make_contest()
        self.root = self.login("MS Sakib", A.app.test_client())
        self.url = f"/api/contests/{self.cid}/appearance"

    def own(self, client=None):
        return (client or self.c).get(f"/api/contests/{self.cid}").json["contest"]["look"]

    def test_a_contest_follows_the_tool_until_a_tool_admin_picks(self):
        self.assertEqual(self.own(), {"phone": {}, "desktop": {}})

    def test_tool_wide_choice_is_separate_for_each_device(self):
        look = self.root.post(TOOL, json={"phone": {"design": "bar", "theme": "dark", "race": "1"}}).json["look"]
        self.assertEqual([look["phone"][k] for k in ("design", "theme", "race")], ["bar", "dark", "1"])
        self.assertEqual([look["desktop"][k] for k in ("design", "theme", "race")], ["classic", "light", "0"])
        self.root.post(TOOL, json={"desktop": {"design": "race"}})
        self.assertEqual((self.look()["phone"]["design"], self.look()["desktop"]["design"]), ("bar", "race"))

    def test_a_contest_can_have_its_own_settings_and_go_back(self):
        new = {"phone": {"design": "podium", "podium": "none", "race": "1"}, "desktop": {"rows": "100"}}
        self.assertEqual(self.root.post(self.url, json=new).json["look"], new)
        self.assertEqual(self.own(A.app.test_client()), new)          # visitors see it too
        self.root.post(self.url, json={"phone": {"design": "", "race": ""}})
        self.assertEqual(self.own(), {"phone": {"podium": "none"}, "desktop": {"rows": "100"}})
        self.root.post(self.url, json={"phone": {"podium": ""}, "desktop": {"rows": ""}})
        with A.app.app_context():
            c = db.session.get(A.Contest, self.cid)
            self.assertEqual((c.look, c.lb_phone), (None, None))

    def test_damaged_contest_settings_are_ignored(self):
        for bad in ("not json", "[1]", '{"phone": 3}', '{"phone": {"race": 1, "rows": "7", "theme": "dark"}}', "null"):
            with A.app.app_context():
                db.session.get(A.Contest, self.cid).look = bad
                db.session.commit()
            self.assertEqual(self.own(), {"phone": {}, "desktop": {}}, bad)

    def test_only_tool_admins_change_looks(self):
        # self.c is the contest's own admin: not enough
        body = {"phone": {"design": "bar"}}
        for client in (self.c, self.login("Someone", A.app.test_client()), A.app.test_client()):
            self.assertEqual(client.post(TOOL, json=body).status_code, 403)
            self.assertEqual(client.get(TOOL).status_code, 403)
            self.assertEqual(client.post(self.url, json=body).status_code, 403)
        self.c.post(f"/api/contests/{self.cid}/config", json={"lb_phone": "bar", "look": body})
        self.assertEqual(self.own()["phone"], {})

    def test_unknown_values_are_refused(self):
        for bad in ({}, {"phone": {}}, {"phone": "bar"}, {"phone": {"design": "neon"}}, {"phone": {"design": ["bar"]}}, {"phone": {"design": None}},
                    {"tablet": {"design": "bar"}}, {"phone": {"design": "bar"}, "desktop": {"design": "x"}}, {"design": "bar"},
                    {"phone": {"rows": 50}}, {"phone": {"my_rank": True}}, {"phone": {"colour": "red"}}):
            self.assertEqual(self.root.post(TOOL, json=bad).json["error_code"], "invalid_value", bad)
            self.assertEqual(self.root.post(self.url, json=bad).json["error_code"], "invalid_value", bad)
        self.assertEqual(self.root.post(TOOL, json={"phone": {"design": ""}}).json["error_code"], "invalid_value")      # the tool has nothing to follow
        self.assertEqual(self.root.post(self.url, json={"phone": {"theme": "dark"}}).json["error_code"], "invalid_value")  # not a contest's business
        self.assertEqual(self.own()["phone"], {})
        self.assertEqual(self.look()["phone"]["design"], "table")

    def test_a_closed_contest_can_change_its_looks_and_changes_are_recorded(self):
        self.root.post(f"/api/contests/{self.cid}/close", json={"closed": True})
        self.assertEqual(self.root.post(self.url, json={"desktop": {"design": "podium", "race": "1"}}).status_code, 200)
        self.root.post(TOOL, json={"phone": {"design": "race"}})
        self.root.post(TOOL, json={"phone": {"design": "race"}})              # no change, no entry
        with A.app.app_context():
            for target, new in (("look_design_desktop", "podium"), ("look_race_desktop", "1")):
                own = AuditLog.query.filter_by(contest_id=self.cid, target=target).all()
                self.assertEqual([(a.old_value, a.new_value) for a in own], [("", new)])
            tool = AuditLog.query.filter_by(action="tool_setting_change", target="lb_phone", new_value="race").all()
            self.assertEqual(len(tool), 1)

    def test_settings_saved_before_devices_were_separate_count_for_both(self):
        with A.app.app_context():
            db.session.add(ToolSetting(name="look_theme", value="dark"))
            db.session.commit()
        self.assertEqual([self.look()[d]["theme"] for d in A.LOOK_DEVICES], ["dark", "dark"])
        self.root.post(TOOL, json={"phone": {"theme": "light"}})
        self.assertEqual([self.look()[d]["theme"] for d in A.LOOK_DEVICES], ["light", "dark"])

    def test_page_and_server_know_the_same_designs(self):
        with open(os.path.join(ROOT, "templates", "index.html"), encoding="utf-8") as f:
            names = re.search(r"const LB_DESIGNS = \[(.*?)\]", f.read()).group(1)
        self.assertEqual(tuple(re.findall(r"'(\w+)'", names)), A.LB_DESIGNS)
        for name in A.LB_DESIGNS:
            self.assertIn("lbd_" + name, A.TRANSLATIONS["en"])


    def look(self, client=None):
        page = (client or A.app.test_client()).get("/").data.decode()
        return json.loads(re.search(r"window\.PS_INITIAL = (\{.*\});", page).group(1))["look"]

    def test_the_page_carries_the_defaults(self):
        one = {"theme": "light", "size": "m", "digits": "lang", "spacing": "normal", "design": "classic", "podium": "auto",
               "race": "0", "my_rank": "1", "legend": "1", "rows": "50"}
        phone = {**one, "design": "table"}          # phones start with the small table
        self.assertEqual(self.look(), {"phone": phone, "desktop": one, "open": list(A.LB_DESIGNS)})
        new = {"theme": "auto", "size": "l", "digits": "latn", "spacing": "tight", "podium": "all", "my_rank": "0", "legend": "0", "rows": "100"}
        self.assertEqual(self.root.post(TOOL, json={"phone": new}).status_code, 200)
        self.assertEqual(self.look()["phone"], {**phone, **new})      # visitors who are not signed in see it too
        self.assertEqual(self.look()["desktop"], one)

    def test_the_open_designs_are_a_list_in_the_known_order(self):
        self.root.post(TOOL, json={"open": ["race", "bar", "bar"]})
        self.assertEqual(self.look()["open"], ["bar", "race"])
        self.root.post(TOOL, json={"open": []})
        self.assertEqual(self.look()["open"], [])                    # none: everybody sees the default
        for bad in ("bar", ["neon"], [1], None, {"bar": 1}):
            self.assertEqual(self.root.post(TOOL, json={"open": bad}).json["error_code"], "invalid_value", bad)

    def test_a_damaged_row_falls_back_to_the_default(self):
        with A.app.app_context():
            db.session.add(ToolSetting(name="look_theme", value="??"))
            db.session.add(ToolSetting(name="look_open", value="bar,??"))
            db.session.commit()
        self.assertEqual((self.look()["phone"]["theme"], self.look()["open"]), ("light", ["bar"]))

    def test_the_panel_offers_exactly_what_the_server_accepts(self):
        with open(os.path.join(ROOT, "templates", "index.html"), encoding="utf-8") as f:
            src = f.read()
        form = src[src.index("const LookForm = {"):src.index("const LOOK_FALLBACK")]
        for key in ("theme", "digits", "spacing", "podium"):
            row = re.search(r"key: '" + key + r"'.*?opts: \[(\[.*?\])\]", form).group(1)
            self.assertEqual(tuple(re.findall(r"\['(\w+)'", row)), A.LOOK[key][1], key)
        self.assertEqual(tuple(re.findall(r"'(\d+)'", re.search(r"key: 'rows'.*?opts: \[(.*?)\]", form).group(1))), A.LOOK["rows"][1])
        sizes = re.search(r"const TEXT_SIZES = \[(.*?)\];", src).group(1)
        self.assertEqual(tuple(re.findall(r"id: '(\w+)'", sizes)), A.LOOK["size"][1])
        fallback = re.search(r"const LOOK_FALLBACK = \{(.*?)\};", src).group(1)
        for key, (default, _ok) in A.LOOK.items():
            self.assertIn(f"{key}: '{default}'", fallback)
        board = re.search(r"const LOOK_BOARD = \[(.*?)\]", src).group(1)
        self.assertEqual(tuple(re.findall(r"'(\w+)'", board)), A.LOOK_CONTEST)


if __name__ == "__main__":
    unittest.main()
