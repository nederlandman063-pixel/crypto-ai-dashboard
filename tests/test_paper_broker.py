from __future__ import annotations

import json
import sys
import unittest
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import paper_broker
import paper_trading


def account():
    return json.loads((ROOT / "data" / "paper_account.json").read_text(encoding="utf-8"))


def config():
    return json.loads((ROOT / "data" / "paper_config.json").read_text(encoding="utf-8"))


def order(document, **overrides):
    values = {
        "order_id": "order-1",
        "decision_id": "decision-1",
        "timestamp": "2026-12-06T10:00:00+00:00",
        "symbol": "BTCUSDT",
        "side": "buy",
        "order_type": "limit",
        "quantity": "1",
        "limit_price": "10000",
        "expires_at": "2026-12-07T10:00:00+00:00",
    }
    values.update(overrides)
    return paper_broker.create_order(document, config(), **values)


def candle(**overrides):
    values = {
        "timestamp": "2026-12-06T10:01:00+00:00",
        "open": "10100",
        "high": "10200",
        "low": "9900",
        "close": "10050",
    }
    values.update(overrides)
    return values


class PaperBrokerTests(unittest.TestCase):
    def test_limit_buy_reserves_notional_and_fee(self):
        document = order(account())
        created = document["orders"][0]
        self.assertEqual(created["status"], "open")
        self.assertEqual(Decimal(created["reserved_usdt"]), Decimal("10010"))
        available_cash, _ = paper_broker.available_resources(document)
        self.assertEqual(available_cash, Decimal("89990"))

    def test_open_orders_cannot_overreserve_cash(self):
        document = order(account(), quantity="9")
        with self.assertRaisesRegex(paper_trading.PaperTradingError, "Insufficient available USDT"):
            order(document, order_id="order-2", quantity="2")

    def test_limit_order_fills_once_when_candle_touches_price(self):
        document = order(account())
        document = paper_broker.process_candle(
            document, config(), symbol="BTCUSDT", candle=candle()
        )
        snapshot = paper_trading.calculate_snapshot(
            document, mark_prices={"BTCUSDT": "10000"}
        )
        self.assertEqual(document["orders"][0]["status"], "filled")
        self.assertEqual(document["orders"][0]["filled_price"], "10000")
        self.assertEqual(snapshot.positions["BTC"].quantity, Decimal("1"))
        self.assertEqual(snapshot.cash, Decimal("89990"))
        self.assertEqual(len(document["events"]), 2)
        repeated = paper_broker.process_candle(
            document, config(), symbol="BTCUSDT", candle=candle()
        )
        self.assertEqual(len(repeated["events"]), 2)

    def test_multiple_orders_same_candle_update_current_document(self):
        document = order(account(), order_id="first", quantity="0.5")
        document = order(document, order_id="second", quantity="0.5")
        processed = paper_broker.process_candle(document, config(), symbol="BTCUSDT", candle=candle())
        self.assertEqual([item["status"] for item in processed["orders"]], ["filled", "filled"])
        self.assertEqual(len(processed["events"]), 3)

    def test_untouched_limit_remains_open(self):
        document = order(account(), limit_price="9000")
        processed = paper_broker.process_candle(
            document, config(), symbol="BTCUSDT", candle=candle(low="9500")
        )
        self.assertEqual(processed["orders"][0]["status"], "open")
        self.assertEqual(len(processed["events"]), 1)

    def test_candle_at_or_before_order_creation_cannot_fill(self):
        document = order(account())
        processed = paper_broker.process_candle(
            document, config(), symbol="BTCUSDT",
            candle=candle(timestamp="2026-12-06T10:00:00+00:00"),
        )
        self.assertEqual(processed["orders"][0]["status"], "open")

    def test_buy_stop_gap_cannot_spend_reserved_cash_of_another_order(self):
        document = order(account(), order_id="other", quantity="8", limit_price="10000")
        document = order(document, order_id="stop", order_type="stop", limit_price=None,
                         stop_price="10000", quantity="1")
        processed = paper_broker.process_candle(document, config(), symbol="BTCUSDT",
            candle=candle(open="20000", high="20100", low="19900", close="20050"))
        self.assertEqual(processed["orders"][1]["status"], "rejected")
        self.assertEqual(len(processed["events"]), 1)

    def test_market_buy_applies_adverse_slippage_and_fee(self):
        document = order(
            account(),
            order_type="market",
            limit_price=None,
            reference_price="10000",
            expires_at=None,
        )
        processed = paper_broker.process_candle(
            document,
            config(),
            symbol="BTCUSDT",
            candle=candle(open="10000", high="10100", low="9900", close="10020"),
        )
        created = processed["orders"][0]
        self.assertEqual(Decimal(created["filled_price"]), Decimal("10005"))
        self.assertEqual(Decimal(created["fee_usdt"]), Decimal("10.005"))

    def test_sell_stop_uses_gap_price_and_adverse_slippage(self):
        document = paper_trading.append_fill(
            account(),
            fill_id="opening-btc",
            timestamp="2026-12-06T09:00:00+00:00",
            decision_id="opening",
            order_id="opening",
            symbol="BTCUSDT",
            side="buy",
            quantity="1",
            price="10000",
            fee_usdt="10",
        )
        document = order(
            document,
            side="sell",
            order_type="stop",
            limit_price=None,
            stop_price="9500",
        )
        processed = paper_broker.process_candle(
            document,
            config(),
            symbol="BTCUSDT",
            candle=candle(open="9400", high="9450", low="9300", close="9350"),
        )
        self.assertEqual(
            Decimal(processed["orders"][0]["filled_price"]), Decimal("9395.3000")
        )

    def test_take_profit_sell_triggers_with_slippage(self):
        document = paper_trading.append_fill(
            account(),
            fill_id="opening-btc",
            timestamp="2026-12-06T09:00:00+00:00",
            decision_id="opening",
            order_id="opening",
            symbol="BTCUSDT",
            side="buy",
            quantity="1",
            price="10000",
            fee_usdt="10",
        )
        document = order(
            document,
            side="sell",
            order_type="take_profit",
            limit_price=None,
            stop_price="11000",
        )
        processed = paper_broker.process_candle(
            document,
            config(),
            symbol="BTCUSDT",
            candle=candle(open="10800", high="11100", low="10700", close="11050"),
        )
        self.assertEqual(
            Decimal(processed["orders"][0]["filled_price"]), Decimal("10994.5000")
        )

    def test_cancel_and_expiry_release_reservations(self):
        document = order(account())
        cancelled = paper_broker.cancel_order(
            document, order_id="order-1", timestamp="2026-12-06T10:02:00+00:00"
        )
        self.assertEqual(cancelled["orders"][0]["status"], "cancelled")
        available_cash, _ = paper_broker.available_resources(cancelled)
        self.assertEqual(available_cash, Decimal("100000"))

        expiring = order(account(), expires_at="2026-12-06T10:01:00+00:00")
        expired = paper_broker.process_candle(
            expiring, config(), symbol="BTCUSDT", candle=candle()
        )
        self.assertEqual(expired["orders"][0]["status"], "expired")
        self.assertEqual(len(expired["events"]), 1)

    def test_rejects_invalid_candle_and_kill_switch(self):
        document = order(account())
        with self.assertRaisesRegex(paper_trading.PaperTradingError, "inconsistent"):
            paper_broker.process_candle(
                document,
                config(),
                symbol="BTCUSDT",
                candle=candle(high="9800", low="9900"),
            )
        stopped = config()
        stopped["kill_switch"] = True
        with self.assertRaisesRegex(paper_trading.PaperTradingError, "kill switch"):
            paper_broker.create_order(
                account(),
                stopped,
                order_id="blocked",
                decision_id="decision",
                timestamp="2026-12-06T10:00:00+00:00",
                symbol="BTCUSDT",
                side="buy",
                order_type="market",
                quantity="1",
                reference_price="10000",
            )


if __name__ == "__main__":
    unittest.main()
