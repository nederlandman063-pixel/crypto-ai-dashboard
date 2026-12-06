"""Deterministic accounting core for the isolated paper-trading account."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterable, Mapping

ZERO = Decimal("0")
MONEY_QUANTUM = Decimal("0.01")
QUANTITY_QUANTUM = Decimal("0.00000001")
SUPPORTED_EVENT_TYPES = {"deposit", "fill"}


class PaperTradingError(RuntimeError):
    """Raised when a paper-account invariant would be violated."""


def decimal_value(value: Any, label: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise PaperTradingError(f"{label} must be a valid decimal") from exc
    if not result.is_finite():
        raise PaperTradingError(f"{label} must be finite")
    return result


def decimal_text(value: Decimal) -> str:
    value = value.normalize()
    return format(value, "f") if value != ZERO else "0"


def money_text(value: Decimal) -> str:
    return format(value.quantize(MONEY_QUANTUM), "f")


@dataclass(frozen=True)
class Position:
    asset: str
    quantity: Decimal
    average_cost: Decimal

    @property
    def cost_basis(self) -> Decimal:
        return self.quantity * self.average_cost


@dataclass(frozen=True)
class AccountSnapshot:
    cash: Decimal
    positions: dict[str, Position]
    realized_pnl: Decimal
    fees_paid: Decimal
    turnover: Decimal
    nav: Decimal | None = None
    unrealized_pnl: Decimal | None = None


def load_document(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PaperTradingError(f"Unable to load paper account from {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise PaperTradingError("Paper account must be a JSON object")
    validate_document(value)
    return value


def validate_document(document: Mapping[str, Any]) -> None:
    if document.get("schema_version") != 1:
        raise PaperTradingError("Unsupported paper-account schema_version")
    if not isinstance(document.get("account_id"), str) or not document["account_id"]:
        raise PaperTradingError("Paper account must have an account_id")
    if document.get("base_asset") != "USDT":
        raise PaperTradingError("Paper account currently supports USDT as base_asset only")
    events = document.get("events")
    if not isinstance(events, list) or not events:
        raise PaperTradingError("Paper account must contain at least one ledger event")
    event_ids: set[str] = set()
    for event in events:
        if not isinstance(event, dict):
            raise PaperTradingError("Every ledger event must be an object")
        event_id = event.get("event_id")
        if not isinstance(event_id, str) or not event_id:
            raise PaperTradingError("Every ledger event must have an event_id")
        if event_id in event_ids:
            raise PaperTradingError(f"Duplicate ledger event_id: {event_id}")
        event_ids.add(event_id)
        if event.get("event_type") not in SUPPORTED_EVENT_TYPES:
            raise PaperTradingError(f"Unsupported ledger event_type: {event.get('event_type')}")
        if not isinstance(event.get("timestamp"), str) or not event["timestamp"]:
            raise PaperTradingError(f"Ledger event {event_id} must have a timestamp")
    if not isinstance(document.get("orders"), list):
        raise PaperTradingError("Paper account orders must be a list")
    if not isinstance(document.get("decisions"), list):
        raise PaperTradingError("Paper account decisions must be a list")


def _apply_deposit(event: Mapping[str, Any], cash: Decimal) -> Decimal:
    if event.get("asset") != "USDT":
        raise PaperTradingError("Only USDT deposits are supported")
    amount = decimal_value(event.get("amount"), "deposit amount")
    if amount <= ZERO:
        raise PaperTradingError("Deposit amount must be positive")
    return cash + amount


def _apply_fill(
    event: Mapping[str, Any],
    *,
    cash: Decimal,
    positions: dict[str, Position],
    realized_pnl: Decimal,
    fees_paid: Decimal,
    turnover: Decimal,
) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    symbol = event.get("symbol")
    side = event.get("side")
    if not isinstance(symbol, str) or not symbol.endswith("USDT"):
        raise PaperTradingError("Fill symbol must be a USDT pair")
    if side not in {"buy", "sell"}:
        raise PaperTradingError("Fill side must be buy or sell")
    asset = symbol.removesuffix("USDT")
    quantity = decimal_value(event.get("quantity"), "fill quantity")
    price = decimal_value(event.get("price"), "fill price")
    fee = decimal_value(event.get("fee_usdt"), "fill fee_usdt")
    if quantity <= ZERO or price <= ZERO or fee < ZERO:
        raise PaperTradingError("Fill quantity and price must be positive; fee cannot be negative")
    gross = quantity * price
    current = positions.get(asset, Position(asset, ZERO, ZERO))

    if side == "buy":
        required_cash = gross + fee
        if required_cash > cash:
            raise PaperTradingError(
                f"Insufficient USDT for {event.get('event_id')}: need {money_text(required_cash)}"
            )
        new_quantity = current.quantity + quantity
        new_cost_basis = current.cost_basis + gross + fee
        positions[asset] = Position(asset, new_quantity, new_cost_basis / new_quantity)
        cash -= required_cash
    else:
        if quantity > current.quantity:
            raise PaperTradingError(
                f"Insufficient {asset} for {event.get('event_id')}: "
                f"available {decimal_text(current.quantity)}"
            )
        allocated_cost = current.average_cost * quantity
        cash += gross - fee
        realized_pnl += gross - fee - allocated_cost
        remaining = current.quantity - quantity
        if remaining == ZERO:
            positions.pop(asset, None)
        else:
            positions[asset] = Position(asset, remaining, current.average_cost)

    return cash, realized_pnl, fees_paid + fee, turnover + gross


def calculate_snapshot(
    document: Mapping[str, Any],
    *,
    mark_prices: Mapping[str, Any] | None = None,
) -> AccountSnapshot:
    """Replay immutable ledger events and optionally value positions at mark prices."""

    validate_document(document)
    cash = ZERO
    positions: dict[str, Position] = {}
    realized_pnl = ZERO
    fees_paid = ZERO
    turnover = ZERO

    for event in document["events"]:
        if event["event_type"] == "deposit":
            cash = _apply_deposit(event, cash)
        elif event["event_type"] == "fill":
            cash, realized_pnl, fees_paid, turnover = _apply_fill(
                event,
                cash=cash,
                positions=positions,
                realized_pnl=realized_pnl,
                fees_paid=fees_paid,
                turnover=turnover,
            )
        if cash < ZERO:
            raise PaperTradingError("Ledger produced a negative USDT balance")

    nav: Decimal | None = None
    unrealized_pnl: Decimal | None = None
    if mark_prices is not None:
        market_value = ZERO
        unrealized_pnl = ZERO
        for asset, position in positions.items():
            symbol = f"{asset}USDT"
            if symbol not in mark_prices:
                raise PaperTradingError(f"Missing mark price for {symbol}")
            mark = decimal_value(mark_prices[symbol], f"{symbol} mark price")
            if mark <= ZERO:
                raise PaperTradingError(f"{symbol} mark price must be positive")
            market_value += position.quantity * mark
            unrealized_pnl += position.quantity * (mark - position.average_cost)
        nav = cash + market_value

    return AccountSnapshot(
        cash=cash,
        positions=positions,
        realized_pnl=realized_pnl,
        fees_paid=fees_paid,
        turnover=turnover,
        nav=nav,
        unrealized_pnl=unrealized_pnl,
    )


def append_fill(
    document: Mapping[str, Any],
    *,
    fill_id: str,
    timestamp: str,
    decision_id: str,
    order_id: str,
    symbol: str,
    side: str,
    quantity: Any,
    price: Any,
    fee_usdt: Any,
) -> dict[str, Any]:
    """Return a validated copy with one new immutable fill event."""

    validate_document(document)
    if not fill_id:
        raise PaperTradingError("fill_id is required")
    if any(event["event_id"] == fill_id for event in document["events"]):
        raise PaperTradingError(f"Duplicate fill_id: {fill_id}")
    updated = json.loads(json.dumps(document))
    updated["events"].append(
        {
            "event_id": fill_id,
            "event_type": "fill",
            "timestamp": timestamp,
            "decision_id": decision_id,
            "order_id": order_id,
            "symbol": symbol,
            "side": side,
            "quantity": decimal_text(decimal_value(quantity, "fill quantity")),
            "price": decimal_text(decimal_value(price, "fill price")),
            "fee_usdt": decimal_text(decimal_value(fee_usdt, "fill fee_usdt")),
        }
    )
    calculate_snapshot(updated)
    return updated


def atomic_write_document(path: Path, document: Mapping[str, Any]) -> None:
    """Validate and atomically replace a paper-account JSON document."""

    calculate_snapshot(document)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(document, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def event_ids(events: Iterable[Mapping[str, Any]]) -> set[str]:
    """Expose stable event identifiers for future idempotency checks."""

    return {str(event["event_id"]) for event in events}
