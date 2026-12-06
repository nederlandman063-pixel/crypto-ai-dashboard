import json
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from paper_cycle import fetch_closed_candles, parse_proposal, run_cycle
from paper_trading import PaperTradingError, append_fill, calculate_snapshot


class CycleTests(unittest.TestCase):
    def setUp(self):
        self.account = json.loads((ROOT / "data/paper_account.json").read_text())
        # Production data advances daily; each scenario starts from a fresh ledger.
        self.account["orders"] = []
        self.account["decisions"] = []
        self.account["nav_history"] = []
        self.config = json.loads((ROOT / "data/paper_config.json").read_text())
        self.market = {"as_of": "2026-12-06T10:00:00+00:00",
                       "markets": {s: {"last": 10000} for s in self.config["allowed_symbols"]}}
        self.now = datetime(2026, 12, 6, 10, 10, tzinfo=timezone.utc)

    def test_strict_proposal_and_idempotent_cycle(self):
        updated = run_cycle(self.account, self.config, self.market, now=self.now,
            proposer=lambda _: {"action": "BUY", "symbol": "BTCUSDT", "quantity": "0.5", "reason": "Малая пробная покупка"},
            candle_fetcher=lambda *_: [])
        self.assertEqual(updated["decisions"][0]["status"], "approved")
        self.assertEqual(updated["orders"][0]["status"], "open")
        repeated = run_cycle(updated, self.config, self.market, now=self.now,
            proposer=lambda _: self.fail("duplicate model call"), candle_fetcher=lambda *_: [])
        self.assertEqual(updated, repeated)
        with self.assertRaises(PaperTradingError):
            parse_proposal({"action": "BUY", "symbol": "BTCUSDT", "quantity": "1", "reason": "тест", "extra": 5}, self.config["allowed_symbols"])

    def test_next_cycle_fills_only_factual_future_candle(self):
        first = run_cycle(self.account, self.config, self.market, now=self.now,
            proposer=lambda _: {"action": "BUY", "symbol": "BTCUSDT", "quantity": "0.5", "reason": "Малая пробная покупка"},
            candle_fetcher=lambda *_: [])
        second_market = {**self.market, "as_of": "2026-12-07T10:00:00+00:00"}
        second = run_cycle(first, self.config, second_market,
            now=datetime(2026, 12, 7, 10, 10, tzinfo=timezone.utc),
            proposer=lambda _: {"action": "HOLD", "symbol": None, "quantity": None, "reason": "Ожидание нового сигнала"},
            candle_fetcher=lambda *_: [{"timestamp": "2026-12-06T11:00:00+00:00", "open": "10000", "high": "10100", "low": "9900", "close": "10010"}])
        self.assertEqual(second["orders"][0]["status"], "filled")
        self.assertEqual(calculate_snapshot(second).positions["BTC"].quantity, 0.5)
        self.assertEqual(second["decisions"][-1]["status"], "hold")

    def test_model_failure_becomes_hold(self):
        def failure(_):
            raise RuntimeError("model unavailable")
        updated = run_cycle(self.account, self.config, self.market, now=self.now,
            proposer=failure, candle_fetcher=lambda *_: [])
        self.assertEqual(updated["decisions"][0]["status"], "hold")
        self.assertEqual(updated["orders"], [])

    def test_previous_nav_stops_new_buy_after_daily_loss(self):
        self.account = append_fill(self.account, fill_id="prior-buy", timestamp="2026-12-06T10:00:00Z",
            decision_id="prior", order_id="prior", symbol="BTCUSDT", side="buy",
            quantity="1", price="10000", fee_usdt="10")
        self.account["nav_history"] = [{"date": "2026-12-06", "nav": "100000"}]
        market = {**self.market, "as_of": "2026-12-07T10:00:00+00:00",
                  "markets": {**self.market["markets"], "BTCUSDT": {"last": 7000}}}
        updated = run_cycle(self.account, self.config, market,
            now=datetime(2026, 12, 7, 10, 10, tzinfo=timezone.utc),
            proposer=lambda _: {"action": "BUY", "symbol": "BTCUSDT", "quantity": "0.1", "reason": "Дополнительная пробная покупка"},
            candle_fetcher=lambda *_: [])
        self.assertEqual(updated["decisions"][-1]["status"], "rejected")
        self.assertIn("DAILY_LOSS_LIMIT", updated["decisions"][-1]["reason_codes"])
        self.assertEqual(updated["orders"], [])

    def test_minute_candles_include_only_complete_contiguous_history(self):
        open_ms = int(datetime(2026, 12, 6, 10, 1, tzinfo=timezone.utc).timestamp() * 1000)
        row = [open_ms, "100", "101", "99", "100", "1", open_ms + 59999]
        with patch("paper_cycle.requests.get", return_value=Mock(json=Mock(return_value=[row]))):
            result = fetch_closed_candles("BTCUSDT",
                datetime(2026, 12, 6, 10, 0, 30, tzinfo=timezone.utc),
                datetime(2026, 12, 6, 10, 2, 30, tzinfo=timezone.utc))
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["timestamp"], "2026-12-06T10:01:00+00:00")
        with patch("paper_cycle.requests.get", return_value=Mock(json=Mock(return_value=[]))):
            with self.assertRaises(PaperTradingError):
                fetch_closed_candles("BTCUSDT",
                    datetime(2026, 12, 6, 10, 0, 30, tzinfo=timezone.utc),
                    datetime(2026, 12, 6, 10, 2, 30, tzinfo=timezone.utc))


if __name__ == "__main__":
    unittest.main()
