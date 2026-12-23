"""Leaderboard designs: tool-wide and per contest, separately for phones and computers, tool admins only."""
import os
import re
import unittest

from models import AuditLog, ToolSetting, db
from test_app import A, Base

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOL = "/api/admin/leaderboard-design"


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
        self.assertEqual((r.json["phone"], r.json["desktop"]), ("bar", "classic"))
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


if __name__ == "__main__":
    unittest.main()
