"""app/projection.py tests, on the scanner's saved daily closes (Yahoo spark,
3 months to Oct 19 2026, 19 tickers)."""

import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr

from _load import load, FIX

proj = load("app", "projection")
appm = load("app", "app")
SPARK = os.path.join(FIX, "trader-scanner", "daily-spark-2026-10-19.json")


def run(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = proj.main(argv)
    return code, out.getvalue(), err.getvalue()


class Data(unittest.TestCase):
    def test_closes_from_the_saved_spark(self):
        c = proj.load_closes(["TSLA", "NVDA"], SPARK)
        self.assertEqual(len(c["TSLA"]), 65)
        self.assertEqual(max(c["TSLA"]), "2026-10-19")
        self.assertRaises(proj.ProjectionError, proj.load_closes, ["AAPL"], SPARK)

    def test_holdings(self):
        self.assertEqual(proj.parse_holding("tsla=8@364.18"), {"symbol": "TSLA", "shares": 8.0, "price": 364.18})
        self.assertEqual(proj.parse_holding("BRK.B=2")["price"], None)
        for bad in ("TSLA", "TSLA=-1", "TSLA=8@", "TSLA=0"):
            self.assertRaises(proj.ProjectionError, proj.parse_holding, bad)


class Math(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.closes = proj.load_closes(["TSLA", "NVDA", "MSFT"], SPARK)

    def one(self, **kw):
        h = [proj.parse_holding("TSLA=8@364.18")]
        return proj.project(h, self.closes, **kw)

    def test_same_seed_same_numbers(self):
        a, b = self.one(days=20), self.one(days=20)
        self.assertEqual(a["cases"], b["cases"])
        self.assertNotEqual(a["cases"], self.one(days=20, seed=7)["cases"])

    def test_cases_are_in_order_and_the_fan_widens(self):
        r = self.one(days=20)
        v = [r["cases"][k]["pnl"] for k in ("worst", "bad", "likely", "good", "best")]
        self.assertEqual(v, sorted(v))
        self.assertEqual(len(r["fan"]), 20)
        self.assertLess(r["fan"][0]["p95"] - r["fan"][0]["p5"], r["fan"][-1]["p95"] - r["fan"][-1]["p5"])
        self.assertEqual(sum(r["histogram"]["counts"]), 9801)      # the 1st to the 99th percentile, both ends in
        self.assertEqual(r["cost"], 2913.44)                       # 8 x 364.18

    def test_stop_and_target_cap_the_outcome(self):
        r = self.one(days=5, stop=358.32, target=370.04)
        self.assertEqual(r["cases"]["worst"]["pnl"], -46.88)       # 8 x (358.32 - 364.18), the reel's max loss
        self.assertEqual(r["cases"]["best"]["pnl"], 46.88)
        self.assertAlmostEqual(sum(r["exits"].values()), 100.0, places=0)
        self.assertRaises(proj.ProjectionError, self.one, stop=370.0)
        self.assertRaises(proj.ProjectionError, proj.project,
                          [proj.parse_holding("TSLA=1"), proj.parse_holding("NVDA=1")], self.closes, stop=100)

    def test_the_trend_is_taken_out_unless_asked(self):
        h = [proj.parse_holding(x) for x in ("TSLA=8", "NVDA=10", "MSFT=3")]
        flat = proj.project(h, self.closes, days=60)
        kept = proj.project(h, self.closes, days=60, keep_trend=True)
        self.assertGreater(kept["history"]["trend_pct_a_day"], 0)  # a run-up in those 3 months
        self.assertGreater(kept["cases"]["likely"]["pnl"], flat["cases"]["likely"]["pnl"])

    def test_big_runs_are_trimmed_and_say_so(self):
        h = [proj.parse_holding(x) for x in ("TSLA=1", "NVDA=1", "MSFT=1")]
        r = proj.project(h, self.closes, days=252, paths=50000)
        self.assertLess(r["paths"], 50000)
        self.assertIn("fewer", r["note"])


class Cli(unittest.TestCase):
    def test_text_and_json(self):
        code, out, _ = run(["TSLA=8@364.18", "--days", "5", "--stop", "358.32", "--target", "370.04", "--offline", SPARK])
        self.assertEqual(code, 0)
        self.assertIn("Stop first", out)
        self.assertIn("Not financial advice. Nothing was placed.", out)
        code, out, _ = run(["TSLA=8", "--offline", SPARK, "--json"])
        self.assertEqual(json.loads(out)["days"], 20)

    def test_errors_are_one_plain_line(self):
        code, _, err = run(["ZZZZ=1", "--offline", SPARK])
        self.assertEqual(code, 1)
        self.assertTrue(err.startswith("projection: no saved prices for ZZZZ"))
        self.assertEqual(err.count("\n"), 1)


class AppScreen(unittest.TestCase):
    def setUp(self):
        self.live = tempfile.mkdtemp()
        self.app = appm.App(self.live)

    def tearDown(self):
        self.app.cleanup()
        shutil.rmtree(self.live, ignore_errors=True)

    def test_demo_projection_with_the_command(self):
        r = self.app.projection("demo", {"holdings": [{"symbol": "tsla", "shares": "8", "price": "364.18"}],
                                         "days": "5", "stop": "358.32", "target": "370.04"})
        self.assertEqual(r["command"], "python3 app/projection.py TSLA=8@364.18 --days 5 --stop 358.32 --target 370.04 "
                                       "--offline tests/fixtures/trader-scanner/daily-spark-2026-10-19.json")
        self.assertEqual(r["cases"]["worst"]["pnl"], -46.88)
        self.assertIn("Profit or loss after 5 days", r["text"])

    def test_bad_input_is_refused(self):
        bad = [{"holdings": []}, {"holdings": [{"symbol": "TSLA; ls", "shares": "1"}]},
               {"holdings": [{"symbol": "TSLA", "shares": "1"}], "days": "999"},
               {"holdings": [{"symbol": "AAPL", "shares": "1"}]}]
        for req in bad:
            self.assertRaises(appm.Refused, self.app.projection, "demo", req)


if __name__ == "__main__":
    unittest.main()
