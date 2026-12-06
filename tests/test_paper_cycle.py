import json
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from paper_cycle import parse_proposal, run_cycle
from paper_trading import PaperTradingError, calculate_snapshot


class CycleTests(unittest.TestCase):
    def setUp(self):
        self.account = json.loads((ROOT / "data/paper_account.json").read_text())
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


if __name__ == "__main__":
    unittest.main()
