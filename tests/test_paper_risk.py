import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from paper_risk import assess_order
from paper_trading import append_fill


class RiskTests(unittest.TestCase):
    def setUp(self):
        self.account = json.loads((ROOT / "data/paper_account.json").read_text())
        self.config = json.loads((ROOT / "data/paper_config.json").read_text())
        self.prices = {symbol: "10000" for symbol in self.config["allowed_symbols"]}

    def assess(self, action="BUY", quantity="1", **kwargs):
        return assess_order(self.account, self.config, {"action": action, "symbol": "BTCUSDT", "quantity": quantity}, self.prices, day_start_nav=kwargs.get("start", "100000"), peak_nav=kwargs.get("peak", "100000"))

    def test_buy_within_all_limits(self):
        self.assertEqual(self.assess(quantity="0.5"), [])

    def test_oversized_buy_is_vetoed(self):
        self.assertIn("NEW_POSITION_LIMIT", self.assess(quantity="2"))

    def test_daily_loss_and_drawdown_guard(self):
        self.assertIn("DAILY_LOSS_LIMIT", self.assess(start="110000"))
        self.assertIn("DRAWDOWN_LIMIT", self.assess(peak="120000"))

    def test_sell_cannot_exceed_position(self):
        self.assertIn("INSUFFICIENT_FREE_ASSET", self.assess(action="SELL"))

    def test_drawdown_does_not_veto_protective_sell(self):
        self.account = append_fill(self.account, fill_id="opening", timestamp="2026-12-06T09:00:00+00:00",
            decision_id="opening", order_id="opening", symbol="BTCUSDT", side="buy",
            quantity="1", price="10000", fee_usdt="10")
        self.assertEqual(self.assess(action="SELL", quantity="1", start="120000", peak="120000"), [])

    def test_kill_switch_blocks_hold_or_buy(self):
        self.config["kill_switch"] = True
        self.assertIn("KILL_SWITCH", self.assess())
        self.assertEqual(self.assess(action="HOLD"), ["KILL_SWITCH"])


if __name__ == "__main__":
    unittest.main()
