from __future__ import annotations

import json
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import paper_trading


def base_document():
    return json.loads((ROOT / "data" / "paper_account.json").read_text(encoding="utf-8"))


def add_fill(document, *, fill_id, side, quantity, price, fee):
    return paper_trading.append_fill(
        document,
        fill_id=fill_id,
        timestamp="2026-12-06T12:00:00+00:00",
        decision_id=f"decision-{fill_id}",
        order_id=f"order-{fill_id}",
        symbol="BTCUSDT",
        side=side,
        quantity=quantity,
        price=price,
        fee_usdt=fee,
    )


class PaperTradingAccountingTests(unittest.TestCase):
    def test_bootstrap_account_contains_only_virtual_cash(self):
        snapshot = paper_trading.calculate_snapshot(base_document(), mark_prices={})
        self.assertEqual(snapshot.cash, Decimal("100000.00"))
        self.assertEqual(snapshot.nav, Decimal("100000.00"))
        self.assertEqual(snapshot.positions, {})
        self.assertEqual(snapshot.realized_pnl, Decimal("0"))

    def test_buy_includes_fee_in_average_cost_and_nav(self):
        document = add_fill(
            base_document(), fill_id="fill-buy-1", side="buy", quantity="1", price="10000", fee="10"
        )
        snapshot = paper_trading.calculate_snapshot(
            document, mark_prices={"BTCUSDT": "10000"}
        )
        self.assertEqual(snapshot.cash, Decimal("89990.00"))
        self.assertEqual(snapshot.positions["BTC"].quantity, Decimal("1"))
        self.assertEqual(snapshot.positions["BTC"].average_cost, Decimal("10010"))
        self.assertEqual(snapshot.unrealized_pnl, Decimal("-10"))
        self.assertEqual(snapshot.nav, Decimal("99990.00"))
        self.assertEqual(snapshot.fees_paid, Decimal("10"))

    def test_partial_sell_calculates_realized_pnl_without_changing_average_cost(self):
        document = add_fill(
            base_document(), fill_id="fill-buy-1", side="buy", quantity="1", price="10000", fee="10"
        )
        document = add_fill(
            document, fill_id="fill-sell-1", side="sell", quantity="0.4", price="12000", fee="4.8"
        )
        snapshot = paper_trading.calculate_snapshot(
            document, mark_prices={"BTCUSDT": "12000"}
        )
        self.assertEqual(snapshot.cash, Decimal("94785.20"))
        self.assertEqual(snapshot.positions["BTC"].quantity, Decimal("0.6"))
        self.assertEqual(snapshot.positions["BTC"].average_cost, Decimal("10010"))
        self.assertEqual(snapshot.realized_pnl, Decimal("791.2"))
        self.assertEqual(snapshot.unrealized_pnl, Decimal("1194.0"))
        self.assertEqual(snapshot.nav, Decimal("101985.20"))

    def test_rejects_insufficient_cash_and_asset(self):
        with self.assertRaisesRegex(paper_trading.PaperTradingError, "Insufficient USDT"):
            add_fill(
                base_document(),
                fill_id="too-large-buy",
                side="buy",
                quantity="11",
                price="10000",
                fee="110",
            )
        with self.assertRaisesRegex(paper_trading.PaperTradingError, "Insufficient BTC"):
            add_fill(
                base_document(),
                fill_id="naked-sell",
                side="sell",
                quantity="1",
                price="10000",
                fee="10",
            )

    def test_rejects_duplicate_fill_id(self):
        document = add_fill(
            base_document(), fill_id="same-fill", side="buy", quantity="1", price="10000", fee="10"
        )
        with self.assertRaisesRegex(paper_trading.PaperTradingError, "Duplicate fill_id"):
            add_fill(
                document, fill_id="same-fill", side="buy", quantity="1", price="10000", fee="10"
            )

    def test_requires_all_position_mark_prices(self):
        document = add_fill(
            base_document(), fill_id="fill-buy-1", side="buy", quantity="1", price="10000", fee="10"
        )
        with self.assertRaisesRegex(paper_trading.PaperTradingError, "Missing mark price"):
            paper_trading.calculate_snapshot(document, mark_prices={})

    def test_atomic_round_trip_preserves_valid_document(self):
        document = add_fill(
            base_document(), fill_id="fill-buy-1", side="buy", quantity="1", price="10000", fee="10"
        )
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "paper.json"
            paper_trading.atomic_write_document(path, document)
            loaded = paper_trading.load_document(path)
        self.assertEqual(loaded, document)


if __name__ == "__main__":
    unittest.main()
