"""Appearance: tool-wide defaults, designs open to visitors, and a contest's own leaderboard design (tool admins only)."""
import json
import os
import re
import unittest

from models import AuditLog, ToolSetting, db
from test_app import A, Base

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
        self.url = f"/api/contests/{self.cid}/leaderboard-design"

    def shown(self, client=None):
        return (client or self.c).get(f"/api/contests/{self.cid}").json["contest"]["leaderboard_design"]

    def test_the_existing_design_stays_until_a_tool_admin_picks_another(self):
        d = self.shown()
        self.assertEqual((d["phone"], d["desktop"]), ("classic", "classic"))
        self.assertEqual(d["own"], {"phone": "", "desktop": ""})

    def test_tool_wide_choice_is_separate_for_each_device(self):
        r = self.root.post(TOOL, json={"phone": "bar"})
        self.assertEqual((r.json["look"]["phone"], r.json["look"]["desktop"]), ("bar", "classic"))
        self.root.post(TOOL, json={"desktop": "race"})
        d = self.shown(A.app.test_client())                       # visitors see it too
        self.assertEqual((d["phone"], d["desktop"]), ("bar", "race"))

    def test_a_contest_can_have_its_own_design_and_go_back(self):
        self.root.post(TOOL, json={"phone": "bar", "desktop": "table"})
        d = self.root.post(self.url, json={"phone": "podium"}).json["leaderboard_design"]
        self.assertEqual((d["phone"], d["desktop"]), ("podium", "table"))
        self.root.post(TOOL, json={"phone": "icons", "desktop": "compact"})
        d = self.shown()
        self.assertEqual((d["phone"], d["desktop"]), ("podium", "compact"))   # its own one wins, the other follows the tool
        d = self.root.post(self.url, json={"phone": ""}).json["leaderboard_design"]
        self.assertEqual(d["phone"], "icons")

    def test_only_tool_admins_change_designs(self):
        # self.c is the contest's own admin: not enough
        for client in (self.c, self.login("Someone", A.app.test_client()), A.app.test_client()):
            self.assertEqual(client.post(TOOL, json={"phone": "bar"}).status_code, 403)
            self.assertEqual(client.get(TOOL).status_code, 403)
            self.assertEqual(client.post(self.url, json={"phone": "bar"}).status_code, 403)
        self.c.post(f"/api/contests/{self.cid}/config", json={"lb_phone": "bar", "leaderboard_design": {"phone": "bar"}})
        self.assertEqual(self.shown()["phone"], "classic")

    def test_unknown_values_are_refused(self):
        for bad in ({}, {"phone": "neon"}, {"phone": ["bar"]}, {"phone": None}, {"tablet": "bar"}, {"phone": "bar", "desktop": "x"}):
            self.assertEqual(self.root.post(TOOL, json=bad).json["error_code"], "invalid_value", bad)
            self.assertEqual(self.root.post(self.url, json=bad).json["error_code"], "invalid_value", bad)
        self.assertEqual(self.root.post(TOOL, json={"phone": ""}).json["error_code"], "invalid_value")
        self.assertEqual(self.shown()["phone"], "classic")

    def test_a_closed_contest_can_change_its_looks_and_changes_are_recorded(self):
        self.root.post(f"/api/contests/{self.cid}/close", json={"closed": True})
        self.assertEqual(self.root.post(self.url, json={"desktop": "podium"}).status_code, 200)
        self.root.post(TOOL, json={"phone": "race"})
        self.root.post(TOOL, json={"phone": "race"})              # no change, no entry
        with A.app.app_context():
            own = AuditLog.query.filter_by(contest_id=self.cid, target="leaderboard_design_desktop").all()
            tool = AuditLog.query.filter_by(action="tool_setting_change", target="lb_phone", new_value="race").all()
            self.assertEqual([(a.old_value, a.new_value) for a in own], [("", "podium")])
            self.assertEqual(len(tool), 1)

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
        look = self.look()
        self.assertEqual(look, {"theme": "light", "size": "m", "digits": "lang", "spacing": "normal", "phone": "classic", "desktop": "classic",
                                "podium": "auto", "my_rank": "1", "legend": "1", "rows": "50", "open": list(A.LB_DESIGNS)})
        new = {"theme": "auto", "size": "l", "digits": "latn", "spacing": "tight", "podium": "all", "my_rank": "0", "legend": "0", "rows": "100"}
        self.assertEqual(self.root.post(TOOL, json=new).status_code, 200)
        self.assertEqual({k: self.look()[k] for k in new}, new)      # visitors who are not signed in see it too

    def test_the_open_designs_are_a_list_in_the_known_order(self):
        self.root.post(TOOL, json={"open": ["race", "bar", "bar"]})
        self.assertEqual(self.look()["open"], ["bar", "race"])
        self.root.post(TOOL, json={"open": []})
        self.assertEqual(self.look()["open"], [])                    # none: everybody sees the default
        for bad in ("bar", ["neon"], [1], None, {"bar": 1}):
            self.assertEqual(self.root.post(TOOL, json={"open": bad}).json["error_code"], "invalid_value", bad)

    def test_unknown_settings_and_values_change_nothing(self):
        for bad in ({"theme": "pink"}, {"rows": 50}, {"rows": "7"}, {"my_rank": True}, {"colour": "red"}, {"theme": "dark", "size": "huge"}):
            self.assertEqual(self.root.post(TOOL, json=bad).json["error_code"], "invalid_value", bad)
        self.assertEqual(self.look()["theme"], "light")

    def test_a_damaged_row_falls_back_to_the_default(self):
        with A.app.app_context():
            db.session.add(ToolSetting(name="look_theme", value="??"))
            db.session.add(ToolSetting(name="look_open", value="bar,??"))
            db.session.commit()
        self.assertEqual((self.look()["theme"], self.look()["open"]), ("light", ["bar"]))

    def test_the_panel_offers_exactly_what_the_server_accepts(self):
        with open(os.path.join(ROOT, "templates", "index.html"), encoding="utf-8") as f:
            src = f.read()
        form = src[src.index("const LookForm = {"):src.index("const LOOK_FALLBACK")]
        for key in ("theme", "digits", "spacing", "podium"):
            row = re.search(r"key: '" + key + r"'.*?opts: \[(\[.*?\])\]", form).group(1)
            self.assertEqual(tuple(re.findall(r"\['(\w+)'", row)), A.LOOK[key][2], key)
        self.assertEqual(tuple(re.findall(r"'(\d+)'", re.search(r"key: 'rows'.*?opts: \[(.*?)\]", form).group(1))), A.LOOK["rows"][2])
        sizes = re.search(r"const TEXT_SIZES = \[(.*?)\];", src).group(1)
        self.assertEqual(tuple(re.findall(r"id: '(\w+)'", sizes)), A.LOOK["size"][2])
        fallback = re.search(r"const LOOK_FALLBACK = \{(.*?)\};", src).group(1)
        for key, (_, default, _ok) in A.LOOK.items():
            self.assertIn(f"{key}: '{default}'", fallback)


if __name__ == "__main__":
    unittest.main()
