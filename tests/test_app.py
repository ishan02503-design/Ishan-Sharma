"""app tests: the point-and-click app over the tools. The demo mode runs the
reel's TSLA trade on the saved fixtures, so it must give the README's numbers."""

import http.client
import json
import os
import shutil
import tempfile
import threading
import unittest

from _load import load

appm = load("app", "app")


class Fields(unittest.TestCase):
    def test_only_clean_values_reach_a_command_line(self):
        self.assertEqual(appm.ticker(" tsla "), "TSLA")
        self.assertEqual(appm.ticker("brk.b"), "BRK.B")
        for bad in ("", "TSLA; rm -rf /", "--offline", "TOOLONG", "T SLA"):
            self.assertRaises(appm.Refused, appm.ticker, bad)
        self.assertEqual(appm.tickers("tsla, nvda amd"), ["TSLA", "NVDA", "AMD"])
        self.assertEqual(appm.hhmm("9:45", "at"), "09:45")
        self.assertRaises(appm.Refused, appm.hhmm, "25:00", "at")
        self.assertEqual(appm.stop_rule("OR-MID"), "or-mid")
        self.assertEqual(appm.stop_rule("pct:1"), "pct:1")
        self.assertRaises(appm.Refused, appm.stop_rule, "--write")
        self.assertEqual(appm.target_rule("1r"), "1R")
        self.assertRaises(appm.Refused, appm.target_rule, "1R --json")
        self.assertEqual(appm.number("10000", "replays", 100, 50000, whole=True), "10000")
        self.assertRaises(appm.Refused, appm.number, "1e9", "replays", 100, 50000)

    def test_live_actions_build_the_documented_commands(self):
        self.assertEqual(appm.a_entry({"symbol": "nvda", "setup": "level", "level": "190.25"}, False),
                         ["check", "NVDA", "--write", "--setup", "level", "--level", "190.25"])
        self.assertEqual(appm.a_exit({"stop": "or-mid", "target": "1R"}, False),
                         ["plan", "--stop", "or-mid", "--target", "1R", "--write"])
        self.assertEqual(appm.a_scan_orb({"at": "10:15"}, False), ["orb", "--at", "10:15"])
        self.assertEqual(appm.a_news({"tickers": "TSLA", "hours": "12"}, False),
                         ["--tickers", "TSLA", "--hours", "12"])

    def test_demo_refuses_what_needs_today(self):
        self.assertRaises(appm.Refused, appm.a_scan_daily, {}, True)
        self.assertRaises(appm.Refused, appm.a_scan_universe, {}, True)
        self.assertRaises(appm.Refused, appm.a_analyst, {"tickers": "NVDA"}, True)

    def test_no_action_places_an_order(self):
        tools = set(t for t, _ in appm.ACTIONS.values())
        self.assertIn("broker", tools)
        broker = [b({}, True)[0] for t, b in appm.ACTIONS.values() if t == "broker"]
        self.assertEqual(sorted(broker), ["log", "show"])   # never approve, result or fill


class DemoTrade(unittest.TestCase):
    """The reel, clicked through: the same numbers as the README."""

    @classmethod
    def setUpClass(cls):
        cls.live = tempfile.mkdtemp()
        cls.app = appm.App(cls.live)

    @classmethod
    def tearDownClass(cls):
        cls.app.cleanup()
        shutil.rmtree(cls.live, ignore_errors=True)

    def run_step(self, action, fields=None):
        r = self.app.run("demo", action, fields or {})
        self.assertEqual(r["err"], "", r["err"])
        return r

    def test_the_whole_trade(self):
        r = self.run_step("scan_orb")
        self.assertIn("42 of 231 charts", r["out"])
        self.assertIn("TSLA", r["out"])
        self.assertTrue(r["command"].startswith("python3 trader-scanner/scan.py orb --offline tests/fixtures/"))
        r = self.run_step("entry", {"symbol": "TSLA"})
        self.assertEqual(r["code"], 0)
        self.assertIn("TRIGGERED 10:15 AM at $364.18", r["out"])
        r = self.run_step("exit", {"stop": "or-mid", "target": "1R"})
        self.assertIn("$358.32", r["out"])
        self.assertIn("$370.04", r["out"])
        r = self.run_step("tm_run", {"replays": "10000", "seed": "19"})
        for s in ("29.4 %", "25.5 %", "45.1 %", "fired 33 times: 13 target, 15 stop, 5 neither"):
            self.assertIn(s, r["out"])
        r = self.run_step("budget")
        self.assertIn("8 shares of TSLA = $2,913.44", r["out"])
        self.assertIn("$46.88", r["out"])
        r = self.run_step("risk")
        self.assertEqual(r["code"], 0)
        self.assertIn("PASS  #1 buy TSLA 8 shares", r["out"])
        r = self.run_step("ticket_show")
        self.assertIn("READY", r["out"])
        r = self.run_step("alerts_plan")
        self.assertIn("tsla-plan-stop", r["out"])
        r = self.run_step("alerts_check")
        self.assertIn("Flat by close", r["out"])
        self.assertEqual(appm.files(self.app.demo_dir),
                         ["alerts.json", "config.json", "entry.json", "orders.json", "plan.json",
                          "prices.json", "timemachine.json", "watchlist.json"])
        self.assertEqual(os.listdir(self.live), [])          # the demo never writes to your folder

    def test_more_tools(self):
        self.assertIn("Apple Inc. (AAPL)", self.run_step("analyst", {"tickers": "AAPL", "quarters": "4"})["out"])
        self.assertIn("doc 20035143", self.run_step("pelosi", {"member": "pelosi"})["out"])

    def test_unknown_action_is_refused(self):
        self.assertRaises(appm.Refused, self.app.run, "demo", "place_order", {})
        self.assertRaises(appm.Refused, self.app.run, "nowhere", "risk", {})


class Dashboard(unittest.TestCase):
    def setUp(self):
        self.live = tempfile.mkdtemp()
        self.app = appm.App(self.live)

    def tearDown(self):
        self.app.cleanup()
        shutil.rmtree(self.live, ignore_errors=True)

    def test_positions_carry_cost_last_price_and_pnl(self):
        pf = {"cash": 2086.56, "positions": [{"ticker": "TSLA", "shares": 8.0,
                                              "lots": [{"id": "TSLA-1", "date": "2026-10-19", "shares": 8.0, "cost": 2913.44}]}]}
        rows, total = appm.positions(pf, {"TSLA": {"price": 366.475, "prev_close": 354.72}})
        self.assertEqual(rows[0]["avg_cost"], 364.18)
        self.assertEqual(rows[0]["pnl"], 18.36)                   # 8 x 366.475 - 2,913.44
        self.assertEqual(rows[0]["day_pct"], 3.31)
        self.assertEqual(total, {"value": 2931.8, "cash": 2086.56, "equity": 5018.36, "pnl": 18.36})
        rows, total = appm.positions(pf, {})                      # no quote: no made-up price
        self.assertIsNone(rows[0]["last"])
        self.assertIsNone(rows[0]["pnl"])

    def test_the_demo_dashboard_after_the_trade(self):
        d = self.app.dashboard("demo")
        self.assertTrue(d["clock"]["open"])
        self.assertEqual(d["clock"]["now_new_york"], "2026-10-19 10:55")
        self.assertEqual(d["positions"], [])
        self.assertEqual(d["watch"][0]["symbol"], "TSLA")
        for action in ("entry", "exit", "budget", "alerts_plan"):
            self.app.run("demo", action, {"stop": "or-mid", "target": "1R"})
        self.assertEqual(self.app.demo_fill()["code"], 0)
        d = self.app.dashboard("demo")
        self.assertEqual(d["plan"]["stop"], 358.32)
        self.assertEqual(d["orders"][0]["qty"], "8")
        self.assertEqual([(p["symbol"], p["shares"], p["pnl"]) for p in d["positions"]], [("TSLA", 8.0, 18.36)])
        self.assertEqual(d["total"]["equity"], 5018.36)
        self.assertIsNotNone(d["alerts"])
        self.assertEqual(d["chart_symbol"], "TSLA")
        self.assertEqual(os.listdir(self.live), [])

    def test_demo_candles_with_the_plan_lines(self):
        for action in ("entry", "exit"):
            self.app.run("demo", action, {"stop": "or-mid", "target": "1R"})
        b = self.app.bars("demo", "tsla", "day")
        self.assertEqual(b["interval"], "5m")
        self.assertEqual(len(b["bars"]), 17)                       # 9:30 to 10:50, the saved session
        self.assertEqual((b["plan"]["entry"], b["plan"]["target"]), (364.18, 370.04))
        self.assertRaises(appm.Refused, self.app.bars, "demo", "NVDA", "day")
        self.assertRaises(appm.Refused, self.app.bars, "demo", "TSLA", "5y")


class Settings(unittest.TestCase):
    def setUp(self):
        self.live = tempfile.mkdtemp()
        self.app = appm.App(self.live)

    def tearDown(self):
        self.app.cleanup()
        shutil.rmtree(self.live, ignore_errors=True)

    def test_settings_change_limits_but_never_the_safety_defaults(self):
        s = self.app.save_settings("live", {"budget": "6000", "max_loss_per_trade_usd": "40", "flat_by": "15:50"})
        self.assertEqual(s["editable"]["budget"], 6000)
        self.assertEqual(s["editable"]["max_loss_per_trade_usd"], 40)
        self.assertEqual(s["editable"]["flat_by"], "15:50")
        self.assertEqual(s["locked"], {"paper": True, "allow_short": False, "allow_margin": False,
                                       "allow_options": False, "require_stop": True})
        for k in ("paper", "allow_short", "allow_margin", "allow_options"):
            self.assertRaises(appm.Refused, self.app.save_settings, "live", {k: True})
        self.assertRaises(appm.Refused, self.app.save_settings, "live", {"budget": "-5"})
        with open(os.path.join(self.live, "trader", "config.json")) as fh:
            self.assertIs(json.load(fh)["paper"], True)


class Server(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.live = tempfile.mkdtemp()
        cls.app = appm.App(cls.live)
        cls.httpd = appm.serve(cls.app, 0)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.app.cleanup()
        shutil.rmtree(cls.live, ignore_errors=True)

    def call(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        h = {"Host": "127.0.0.1:%d" % self.port}
        h.update(headers or {})
        c.request(method, path, body=json.dumps(body) if body is not None else None, headers=h)
        r = c.getresponse()
        data = r.read().decode("utf-8")
        c.close()
        return r.status, data

    def test_the_page_carries_the_key_and_the_safety_line(self):
        code, page = self.call("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn(self.app.token, page)
        self.assertIn("Not financial advice", page)
        self.assertIn("never places an order", page)

    def test_requests_without_the_key_or_from_another_host_are_refused(self):
        self.assertEqual(self.call("POST", "/api/run", {"mode": "demo", "action": "risk"})[0], 403)
        self.assertEqual(self.call("POST", "/api/run", {"mode": "demo", "action": "risk"},
                                   {"X-App-Token": "wrong"})[0], 403)
        self.assertEqual(self.call("GET", "/", headers={"Host": "evil.example:%d" % self.port})[0], 403)

    def test_a_run_with_the_key(self):
        key = {"X-App-Token": self.app.token}
        code, data = self.call("POST", "/api/run", {"mode": "demo", "action": "alerts_clock"}, key)
        self.assertEqual(code, 200)
        self.assertIn("NYSE OPEN", json.loads(data)["out"])
        code, data = self.call("POST", "/api/run", {"mode": "demo", "action": "entry", "fields": {"setup": "level", "level": "x"}}, key)
        self.assertEqual(code, 400)
        self.assertIn("type a number", json.loads(data)["error"])


if __name__ == "__main__":
    unittest.main()
