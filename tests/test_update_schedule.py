"""Regression tests: scheduled (automatic) update CHECKS (0.44.0).

Scheduled runs only check GitHub for a newer version; they never write an
update request. No network: updater.check / fetch_branches are stubbed.

Run:  python3 -m unittest discover -s tests
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import datetime
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
_TMP = tempfile.mkdtemp(prefix="artexnx-updsched-")
_ENV = {
    "ARTEXNX_CONFIG": os.path.join(_TMP, "no-config.json"),
    "ARTEXNX_DB": os.path.join(_TMP, "artexnx.db"),
    "ARTEXNX_UI_SETTINGS": os.path.join(_TMP, "webui_settings.json"),
    "ARTEXNX_LOG_DIR": os.path.join(_TMP, "logs"),
    "ARTEXNX_AGENT_URL": "http://127.0.0.1:9",
    "ARTEXNX_WEB_BIND": "127.0.0.1",
    "ARTEXNX_UPDATE_CONF": os.path.join(_TMP, "no-update.conf"),
}
sys.path.insert(0, os.path.join(ROOT, "harness"))
sys.path.insert(0, os.path.join(ROOT, "webui"))

import uisettings  # noqa: E402
import updater  # noqa: E402


def ts(y, mo, d, h, mi):
    return datetime(y, mo, d, h, mi).timestamp()  # naive on purpose: schedule is server local time


class ScheduleMath(unittest.TestCase):
    # 2026-12-02 is a Wednesday.
    NOW = ts(2026, 12, 2, 10, 0)

    def test_off_never_due(self):
        self.assertFalse(updater.check_due("off", "03:00", "mon", 0, self.NOW))
        self.assertIsNone(updater.next_check_at("off", "03:00", "mon", 0, self.NOW))

    def test_hourly(self):
        self.assertTrue(updater.check_due("hourly", "", "", self.NOW - 3601, self.NOW))
        self.assertFalse(updater.check_due("hourly", "", "", self.NOW - 600, self.NOW))
        self.assertEqual(updater.next_check_at("hourly", "", "", self.NOW - 600, self.NOW),
                         self.NOW - 600 + 3600)

    def test_daily(self):
        today3 = ts(2026, 12, 2, 3, 0)
        self.assertTrue(updater.check_due("daily", "03:00", "", today3 - 60, self.NOW))
        self.assertFalse(updater.check_due("daily", "03:00", "", today3 + 60, self.NOW))
        # Slot later today has not come yet -> yesterday's slot governs.
        self.assertFalse(updater.check_due("daily", "23:30", "",
                                           ts(2026, 12, 1, 23, 45), self.NOW))
        self.assertEqual(updater.next_check_at("daily", "03:00", "", today3 + 60, self.NOW),
                         ts(2026, 12, 3, 3, 0))

    def test_weekly(self):
        mon = ts(2026, 11, 30, 3, 0)
        self.assertTrue(updater.check_due("weekly", "03:00", "mon", mon - 60, self.NOW))
        self.assertFalse(updater.check_due("weekly", "03:00", "mon", mon + 60, self.NOW))
        # Friday's slot is in the future; last Friday's was checked.
        self.assertFalse(updater.check_due("weekly", "03:00", "fri",
                                           ts(2026, 11, 27, 4, 0), self.NOW))
        self.assertEqual(updater.next_check_at("weekly", "03:00", "fri",
                                               ts(2026, 11, 27, 4, 0), self.NOW),
                         ts(2026, 12, 4, 3, 0))

    def test_newer_branches_respects_installed_ref(self):
        data = {"branches": [{"name": "main", "version": "1.0.0"},
                             {"name": "dev", "version": "1.1.0"},
                             {"name": "old", "version": "0.1.0"}]}
        self.assertEqual([b["name"] for b in updater.newer_branches(data, "0.9.0")],
                         ["main", "dev"])
        self.assertEqual([b["name"] for b in updater.newer_branches(data, "0.9.0", "main")],
                         ["main"])
        self.assertEqual(updater.newer_branches(data, "1.0.0", "main"), [])


class SettingsSanitize(unittest.TestCase):
    def test_defaults_and_bad_values(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "s.json")
            with mock.patch.dict(os.environ, {"ARTEXNX_UI_SETTINGS": path}):
                s = uisettings.load_settings({})
                self.assertEqual(s["update_check_schedule"], "off")
                s = uisettings.save_settings({}, {"update_check_schedule": "minutely",
                                                  "update_check_time": "25:00",
                                                  "update_check_day": "funday",
                                                  "update_check_result": "junk"})
                self.assertEqual((s["update_check_schedule"], s["update_check_time"],
                                  s["update_check_day"]), ("off", "03:00", "mon"))
                self.assertEqual(s["update_check_result"]["newer"], [])
                s = uisettings.save_settings({}, {"update_check_time": "7:05"})
                self.assertEqual(s["update_check_time"], "07:05")


webapp = None


class ScheduleService(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        global webapp
        cls._saved_env = {k: os.environ.get(k) for k in _ENV}
        cls._saved_mods = {m: sys.modules.pop(m) for m in ("app", "api") if m in sys.modules}
        os.environ.update(_ENV)
        updater.CONF_PATH = _ENV["ARTEXNX_UPDATE_CONF"]
        import app
        webapp = app

    @classmethod
    def tearDownClass(cls):
        for m in ("app", "api"):
            sys.modules.pop(m, None)
        sys.modules.update(cls._saved_mods)
        for k, v in cls._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def setUp(self):
        try:
            os.remove(_ENV["ARTEXNX_UI_SETTINGS"])
        except OSError:
            pass
        with updater._cache_lock:
            updater._cache.update(at=0.0, repo="", data=None)
        webapp.app.config["TESTING"] = True
        self.c = webapp.app.test_client()

    def test_api_set_and_validate(self):
        r = self.c.patch("/api/v1/updates/schedule",
                         json={"schedule": "weekly", "time": "04:30", "day": "fri"})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        s = uisettings.load_settings(webapp.CFG)
        self.assertEqual((s["update_check_schedule"], s["update_check_time"],
                          s["update_check_day"]), ("weekly", "04:30", "fri"))
        r = self.c.get("/api/v1/updates/schedule")
        d = r.get_json()["data"] if "data" in r.get_json() else r.get_json()
        self.assertEqual(d["schedule"], "weekly")
        self.assertIsNotNone(d["next_check"])
        for bad in ({"schedule": "minutely"}, {"schedule": "daily", "time": "9pm"},
                    {"schedule": "weekly", "day": "xyz"}, {"time": "03:00"}):
            self.assertEqual(self.c.patch("/api/v1/updates/schedule", json=bad).status_code,
                             400, bad)

    def test_form_route(self):
        r = self.c.post("/settings/update/schedule", data={"schedule": "daily",
                                                           "time": "02:15", "day": "mon"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(uisettings.load_settings(webapp.CFG)["update_check_schedule"], "daily")
        self.assertIn(b"upd-sched", self.c.get("/settings").data)

    def test_scheduled_check_records_and_never_applies(self):
        branches = [{"name": "main", "version": "999.0.0", "error": ""}]
        with mock.patch.object(updater, "fetch_branches", return_value=branches), \
                mock.patch.object(updater, "write_request") as wr:
            data = webapp.svc_update_check(force=True, scheduled=True)
            wr.assert_not_called()
        self.assertEqual(data["branches"][0]["compare"], "newer")
        s = uisettings.load_settings(webapp.CFG)
        self.assertGreater(s["update_check_last"], 0)
        self.assertEqual(s["update_check_result"]["newer"],
                         [{"name": "main", "version": "999.0.0"}])
        # Badge survives a restart (empty in-memory cache) via the saved result.
        with updater._cache_lock:
            updater._cache.update(at=0.0, repo="", data=None)
        self.assertEqual([b["version"] for b in webapp._update_available()], ["999.0.0"])
        self.assertIn(b"update 999.0.0", self.c.get("/settings").data)

    def test_loop_only_checks_when_due(self):
        uisettings.save_settings(webapp.CFG, {"update_check_schedule": "hourly"})
        calls = []
        waits = iter([False, True])   # one loop iteration, then "shutting down"
        with mock.patch.object(webapp._SHUTTING_DOWN, "wait", side_effect=lambda t: next(waits)), \
                mock.patch.object(webapp, "svc_update_check",
                                  side_effect=lambda **kw: calls.append(kw)):
            webapp._update_check_loop()
        self.assertEqual(calls, [{"force": True, "scheduled": True}])
        uisettings.save_settings(webapp.CFG, {"update_check_schedule": "off"})
        waits = iter([False, True])
        with mock.patch.object(webapp._SHUTTING_DOWN, "wait", side_effect=lambda t: next(waits)), \
                mock.patch.object(webapp, "svc_update_check",
                                  side_effect=lambda **kw: calls.append(kw)):
            webapp._update_check_loop()
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
