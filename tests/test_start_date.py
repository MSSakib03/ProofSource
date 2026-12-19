"""The start of a running contest can move, but only after the warning was accepted."""
from datetime import timedelta

from test_app import A, Base, db, Contest, utcnow  # noqa: F401
import os


def _fmt(dt):
    return dt.strftime("%Y-%m-%dT%H:%M")


class StartDateTests(Base):
    def test_running_contest_start_needs_the_confirmation(self):
        cid = self.make_contest()
        with A.app.app_context():
            start = db.session.get(Contest, cid).start_time
        new = start + timedelta(days=2)
        r = self.c.post(f"/api/contests/{cid}/config", json={"start_time": _fmt(new)})
        self.assertEqual(r.json["error_code"], "start_locked")
        with A.app.app_context():
            self.assertEqual(db.session.get(Contest, cid).start_time, start)
        r = self.c.post(f"/api/contests/{cid}/config", json={"start_time": _fmt(new), "confirm_start_change": True})
        self.assertTrue(r.json.get("success"), r.json)
        with A.app.app_context():
            self.assertEqual(db.session.get(Contest, cid).start_time.replace(second=0, microsecond=0), new.replace(second=0, microsecond=0))
            self.assertTrue(A.AuditLog.query.filter_by(contest_id=cid, action="contest_dates_change").count())

    def test_confirmation_alone_changes_nothing_else(self):
        cid = self.make_contest()
        with A.app.app_context():
            start = db.session.get(Contest, cid).start_time
        r = self.c.post(f"/api/contests/{cid}/config", json={"start_time": _fmt(start), "confirm_start_change": True, "slug": "other"})
        self.assertEqual(r.json["error_code"], "slug_locked")          # the other locks stay

    def test_central_start_moves_only_with_the_confirmation(self):
        self.login("MS Sakib")
        now = utcnow()
        body = {"title": "Indic", "slug": "indic3", "start_time": _fmt(now - timedelta(days=1)), "end_time": _fmt(now + timedelta(days=9)),
                "projects": [{"wiki_domain": "bn.wikisource.org"}]}
        self.assertTrue(self.c.post("/api/central", json=body).json["success"])
        r = self.c.post("/api/central/indic3/config", json={"start_time": _fmt(now - timedelta(days=3))})
        self.assertEqual(r.json["error_code"], "start_locked")
        r = self.c.post("/api/central/indic3/config", json={"start_time": _fmt(now - timedelta(days=3)), "confirm_start_change": True})
        self.assertTrue(r.json.get("success"), r.json)

    def test_the_form_asks_before_sending(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        tpl = open(os.path.join(root, "templates", "index.html"), encoding="utf-8").read()
        self.assertIn("confirm_start_change = true", tpl)
        self.assertIn("warn_start_changed", tpl)
        self.assertIn("this._startConfirmed", tpl)


class RestoreKeepsTheStart(Base):
    def _backup(self, cid):
        import json
        return json.loads(self.c.get(f"/api/contests/{cid}/backup.json").data)

    def _restore(self, cid, payload):
        import io, json
        return self.c.post(f"/api/contests/{cid}/restore", data={"file": (io.BytesIO(json.dumps(payload).encode()), "b.json")},
                           content_type="multipart/form-data")

    def test_an_older_backup_does_not_move_the_start_of_a_running_contest(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1)})
        payload = self._backup(cid)
        with A.app.app_context():
            start = db.session.get(Contest, cid).start_time
        moved = start + timedelta(days=1)
        r = self.c.post(f"/api/contests/{cid}/config", json={"start_time": _fmt(moved), "confirm_start_change": True})
        self.assertTrue(r.json.get("success"), r.json)
        r = self._restore(cid, payload)                     # the backup still carries the old start
        self.assertTrue(r.json["success"], r.json)
        self.assertTrue(r.json["start_kept"])
        with A.app.app_context():
            self.assertEqual(db.session.get(Contest, cid).start_time.replace(second=0, microsecond=0), moved.replace(second=0, microsecond=0))

    def test_a_contest_that_has_not_begun_takes_the_start_from_the_backup(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1)})
        payload = self._backup(cid)
        later = utcnow() + timedelta(days=3)
        with A.app.app_context():
            c = db.session.get(Contest, cid)
            c.start_time, c.end_time = later, later + timedelta(days=5)
            db.session.commit()
        r = self._restore(cid, payload)
        self.assertTrue(r.json["success"], r.json)
        self.assertFalse(r.json["start_kept"])

    def test_notice_state_survives_a_restore(self):
        cid = self.make_contest(entries={1: ("Alice", 3, 1)})
        stamp = utcnow().replace(microsecond=0)
        with A.app.app_context():
            from models import ContestPage
            ContestPage.query.filter_by(contest_id=cid).first().notified_at = stamp
            db.session.commit()
        payload = self._backup(cid)
        self.assertTrue(self._restore(cid, payload).json["success"])
        with A.app.app_context():
            from models import ContestPage
            self.assertEqual(ContestPage.query.filter_by(contest_id=cid).first().notified_at, stamp)
