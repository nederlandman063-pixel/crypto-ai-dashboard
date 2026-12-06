import json
import sys
import unittest
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from paper_metrics import calculate_metrics
from paper_trading import append_fill, calculate_snapshot


class PerformanceTests(unittest.TestCase):
    def setUp(self):
        self.account = json.loads((ROOT / "data/paper_account.json").read_text())
        self.account["events"] = self.account["events"][:1]
        self.account["orders"] = []
        self.account["decisions"] = []
        self.account["nav_history"] = []

    def test_daily_drawdown_and_btc_benchmark(self):
        self.account["nav_history"] = [
            {"date": "2026-12-06", "nav": "110000"},
            {"date": "2026-12-07", "nav": "90000"},
        ]
        reports = [
            {"date": "2026-12-07", "market_snapshot": {"markets": {"BTCUSDT": {"last": "110"}}}},
            {"date": "2026-12-06", "market_snapshot": {"markets": {"BTCUSDT": {"last": "100"}}}},
        ]
        result = calculate_metrics(self.account, reports, Decimal("90000"))
        self.assertEqual(result["total_return"], "-0.1")
        self.assertEqual(result["btc_hold_return"], "0.1")
        self.assertEqual(Decimal(result["max_drawdown"]), Decimal("20000") / Decimal("110000"))
        self.assertIsNone(result["sharpe"])

    def test_exit_wins_and_fees_come_from_ledger(self):
        self.account = append_fill(self.account, fill_id="buy", timestamp="2026-12-06T10:00:00Z",
            decision_id="d1", order_id="o1", symbol="BTCUSDT", side="buy",
            quantity="1", price="10000", fee_usdt="10")
        self.account = append_fill(self.account, fill_id="sell", timestamp="2026-12-07T10:00:00Z",
            decision_id="d2", order_id="o2", symbol="BTCUSDT", side="sell",
            quantity="1", price="11000", fee_usdt="11")
        nav = calculate_snapshot(self.account).cash
        result = calculate_metrics(self.account, [], nav)
        self.assertEqual(result["evaluated_exits"], 1)
        self.assertEqual(result["win_rate"], "1")
        self.assertEqual(result["fees_usdt"], "21")
        self.assertEqual(result["turnover_usdt"], "21000")
        self.assertEqual(result["total_return"], "0.00979")


if __name__ == "__main__":
    unittest.main()
