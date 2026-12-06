"""Virtual Spot broker for deterministic paper-order lifecycle and candle fills."""

from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal
from typing import Any, Mapping

from paper_trading import (
    ZERO,
    PaperTradingError,
    append_fill,
    calculate_snapshot,
    decimal_text,
    decimal_value,
    money_text,
    validate_document,
)

OPEN_STATUS = "open"
TERMINAL_STATUSES = {"filled", "cancelled", "expired", "rejected"}
ORDER_TYPES = {"market", "limit", "stop", "take_profit"}


def _copy(value: Mapping[str, Any]) -> dict[str, Any]:
    return json.loads(json.dumps(value))


def _parse_timestamp(value: str, label: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError) as exc:
        raise PaperTradingError(f"{label} must be an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        raise PaperTradingError(f"{label} must include a timezone")
    return parsed


def _execution_config(config: Mapping[str, Any]) -> tuple[Decimal, Decimal]:
    execution = config.get("execution")
    if not isinstance(execution, Mapping):
        raise PaperTradingError("Paper config must contain execution settings")
    fee_rate = decimal_value(execution.get("fee_rate"), "execution fee_rate")
    slippage_rate = decimal_value(
        execution.get("market_slippage_rate"), "execution market_slippage_rate"
    )
    if not ZERO <= fee_rate < Decimal("1"):
        raise PaperTradingError("execution fee_rate must be between 0 and 1")
    if not ZERO <= slippage_rate < Decimal("1"):
        raise PaperTradingError("execution market_slippage_rate must be between 0 and 1")
    return fee_rate, slippage_rate


def _open_orders(document: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [order for order in document["orders"] if order.get("status") == OPEN_STATUS]


def available_resources(document: Mapping[str, Any]) -> tuple[Decimal, dict[str, Decimal]]:
    """Return cash and quantities not reserved by currently open orders."""

    snapshot = calculate_snapshot(document)
    reserved_cash = sum(
        (decimal_value(order.get("reserved_usdt", "0"), "reserved_usdt") for order in _open_orders(document)),
        ZERO,
    )
    reserved_assets: dict[str, Decimal] = {}
    for order in _open_orders(document):
        quantity = decimal_value(order.get("reserved_quantity", "0"), "reserved_quantity")
        if quantity:
            asset = str(order["symbol"]).removesuffix("USDT")
            reserved_assets[asset] = reserved_assets.get(asset, ZERO) + quantity
    available_assets = {
        asset: position.quantity - reserved_assets.get(asset, ZERO)
        for asset, position in snapshot.positions.items()
    }
    if snapshot.cash - reserved_cash < ZERO or any(value < ZERO for value in available_assets.values()):
        raise PaperTradingError("Open orders reserve more resources than the ledger owns")
    return snapshot.cash - reserved_cash, available_assets


def _reservation_price(
    order_type: str,
    *,
    limit_price: Decimal | None,
    stop_price: Decimal | None,
    reference_price: Decimal | None,
    slippage_rate: Decimal,
) -> Decimal:
    if order_type == "limit":
        if limit_price is None or limit_price <= ZERO:
            raise PaperTradingError("limit order requires a positive limit_price")
        return limit_price
    if order_type in {"stop", "take_profit"}:
        if stop_price is None or stop_price <= ZERO:
            raise PaperTradingError(f"{order_type} order requires a positive stop_price")
        return stop_price * (Decimal("1") + slippage_rate)
    if reference_price is None or reference_price <= ZERO:
        raise PaperTradingError("market order requires a positive reference_price")
    return reference_price * (Decimal("1") + slippage_rate)


def create_order(
    document: Mapping[str, Any],
    config: Mapping[str, Any],
    *,
    order_id: str,
    decision_id: str,
    timestamp: str,
    symbol: str,
    side: str,
    order_type: str,
    quantity: Any,
    limit_price: Any | None = None,
    stop_price: Any | None = None,
    reference_price: Any | None = None,
    expires_at: str | None = None,
) -> dict[str, Any]:
    """Create an open virtual order after reserving sufficient paper resources."""

    validate_document(document)
    _parse_timestamp(timestamp, "order timestamp")
    if expires_at is not None and _parse_timestamp(expires_at, "expires_at") <= _parse_timestamp(
        timestamp, "order timestamp"
    ):
        raise PaperTradingError("expires_at must be later than the order timestamp")
    if config.get("kill_switch") is not False:
        raise PaperTradingError("Paper trading kill switch is active")
    if config.get("mode") not in {"shadow", "paper"}:
        raise PaperTradingError("Paper config mode must be shadow or paper")
    allowed = config.get("allowed_symbols")
    if not isinstance(allowed, list) or symbol not in allowed:
        raise PaperTradingError(f"Symbol {symbol} is not allowed by paper config")
    if side not in {"buy", "sell"}:
        raise PaperTradingError("Order side must be buy or sell")
    if order_type not in ORDER_TYPES:
        raise PaperTradingError(f"Unsupported order_type: {order_type}")
    if order_type == "take_profit" and side != "sell":
        raise PaperTradingError("Spot take_profit currently supports sell orders only")
    if not order_id or any(order.get("order_id") == order_id for order in document["orders"]):
        raise PaperTradingError(f"Duplicate or empty order_id: {order_id}")

    order_quantity = decimal_value(quantity, "order quantity")
    if order_quantity <= ZERO:
        raise PaperTradingError("Order quantity must be positive")
    parsed_limit = None if limit_price is None else decimal_value(limit_price, "limit_price")
    parsed_stop = None if stop_price is None else decimal_value(stop_price, "stop_price")
    parsed_reference = (
        None if reference_price is None else decimal_value(reference_price, "reference_price")
    )
    fee_rate, slippage_rate = _execution_config(config)
    reservation_price = _reservation_price(
        order_type,
        limit_price=parsed_limit,
        stop_price=parsed_stop,
        reference_price=parsed_reference,
        slippage_rate=slippage_rate,
    )
    available_cash, available_assets = available_resources(document)
    asset = symbol.removesuffix("USDT")
    reserved_usdt = ZERO
    reserved_quantity = ZERO
    if side == "buy":
        reserved_usdt = order_quantity * reservation_price * (Decimal("1") + fee_rate)
        if reserved_usdt > available_cash:
            raise PaperTradingError(
                f"Insufficient available USDT: need {money_text(reserved_usdt)}, "
                f"available {money_text(available_cash)}"
            )
    else:
        reserved_quantity = order_quantity
        available_quantity = available_assets.get(asset, ZERO)
        if reserved_quantity > available_quantity:
            raise PaperTradingError(
                f"Insufficient available {asset}: need {decimal_text(reserved_quantity)}, "
                f"available {decimal_text(available_quantity)}"
            )

    updated = _copy(document)
    updated["orders"].append(
        {
            "order_id": order_id,
            "decision_id": decision_id,
            "symbol": symbol,
            "side": side,
            "order_type": order_type,
            "quantity": decimal_text(order_quantity),
            "limit_price": None if parsed_limit is None else decimal_text(parsed_limit),
            "stop_price": None if parsed_stop is None else decimal_text(parsed_stop),
            "reference_price": None
            if parsed_reference is None
            else decimal_text(parsed_reference),
            "status": OPEN_STATUS,
            "created_at": timestamp,
            "expires_at": expires_at,
            "reserved_usdt": decimal_text(reserved_usdt),
            "reserved_quantity": decimal_text(reserved_quantity),
            "fill_id": None,
            "filled_at": None,
            "filled_price": None,
            "fee_usdt": None,
            "status_history": [
                {"status": OPEN_STATUS, "timestamp": timestamp, "reason": "order_created"}
            ],
        }
    )
    available_resources(updated)
    return updated


def _transition_order(
    document: dict[str, Any],
    order: dict[str, Any],
    *,
    status: str,
    timestamp: str,
    reason: str,
) -> None:
    if order.get("status") != OPEN_STATUS:
        raise PaperTradingError(f"Order {order.get('order_id')} is not open")
    if status not in TERMINAL_STATUSES:
        raise PaperTradingError(f"Invalid terminal order status: {status}")
    order["status"] = status
    order["reserved_usdt"] = "0"
    order["reserved_quantity"] = "0"
    order.setdefault("status_history", []).append(
        {"status": status, "timestamp": timestamp, "reason": reason}
    )


def cancel_order(
    document: Mapping[str, Any], *, order_id: str, timestamp: str, reason: str = "manual_cancel"
) -> dict[str, Any]:
    _parse_timestamp(timestamp, "cancel timestamp")
    updated = _copy(document)
    order = next((item for item in updated["orders"] if item.get("order_id") == order_id), None)
    if order is None:
        raise PaperTradingError(f"Unknown order_id: {order_id}")
    _transition_order(updated, order, status="cancelled", timestamp=timestamp, reason=reason)
    available_resources(updated)
    return updated


def _validated_candle(candle: Mapping[str, Any]) -> tuple[Decimal, Decimal, Decimal, Decimal, str]:
    opened = decimal_value(candle.get("open"), "candle open")
    high = decimal_value(candle.get("high"), "candle high")
    low = decimal_value(candle.get("low"), "candle low")
    close = decimal_value(candle.get("close"), "candle close")
    timestamp = candle.get("timestamp")
    if any(value <= ZERO for value in (opened, high, low, close)):
        raise PaperTradingError("Candle prices must be positive")
    if high < max(opened, low, close) or low > min(opened, high, close):
        raise PaperTradingError("Candle OHLC values are inconsistent")
    if not isinstance(timestamp, str):
        raise PaperTradingError("Candle timestamp is required")
    _parse_timestamp(timestamp, "candle timestamp")
    return opened, high, low, close, timestamp


def _fill_price(
    order: Mapping[str, Any],
    *,
    opened: Decimal,
    high: Decimal,
    low: Decimal,
    slippage_rate: Decimal,
) -> Decimal | None:
    side = order["side"]
    order_type = order["order_type"]
    if order_type == "market":
        multiplier = Decimal("1") + slippage_rate if side == "buy" else Decimal("1") - slippage_rate
        return opened * multiplier
    if order_type == "limit":
        limit_price = decimal_value(order["limit_price"], "order limit_price")
        touched = low <= limit_price if side == "buy" else high >= limit_price
        return limit_price if touched else None
    trigger = decimal_value(order["stop_price"], "order stop_price")
    if order_type == "stop":
        touched = high >= trigger if side == "buy" else low <= trigger
        if not touched:
            return None
        base = max(opened, trigger) if side == "buy" else min(opened, trigger)
        multiplier = Decimal("1") + slippage_rate if side == "buy" else Decimal("1") - slippage_rate
        return base * multiplier
    if order_type == "take_profit":
        if high < trigger:
            return None
        return trigger * (Decimal("1") - slippage_rate)
    raise PaperTradingError(f"Unsupported order_type: {order_type}")


def process_candle(
    document: Mapping[str, Any],
    config: Mapping[str, Any],
    *,
    symbol: str,
    candle: Mapping[str, Any],
) -> dict[str, Any]:
    """Expire or fill matching open orders against one factual OHLC candle."""

    validate_document(document)
    opened, high, low, _close, timestamp = _validated_candle(candle)
    candle_time = _parse_timestamp(timestamp, "candle timestamp")
    fee_rate, slippage_rate = _execution_config(config)
    updated = _copy(document)

    for order_id in [item["order_id"] for item in updated["orders"]]:
        order = next(item for item in updated["orders"] if item["order_id"] == order_id)
        if order.get("status") != OPEN_STATUS or order.get("symbol") != symbol:
            continue
        # The candle's open time must be after order creation. Otherwise its
        # high/low may have occurred before the order existed.
        if candle_time <= _parse_timestamp(order["created_at"], "created_at"):
            continue
        expires_at = order.get("expires_at")
        if expires_at is not None and _parse_timestamp(expires_at, "expires_at") <= candle_time:
            _transition_order(
                updated,
                order,
                status="expired",
                timestamp=timestamp,
                reason="time_in_force_expired",
            )
            continue
        price = _fill_price(
            order,
            opened=opened,
            high=high,
            low=low,
            slippage_rate=slippage_rate,
        )
        if price is None:
            continue
        quantity = decimal_value(order["quantity"], "order quantity")
        fee = quantity * price * fee_rate
        # A buy stop can gap past its reserved trigger. Reject a fill rather
        # than spending funds reserved by another order.
        free_cash, _ = available_resources(updated)
        own_reserve = decimal_value(order["reserved_usdt"], "reserved_usdt")
        if order["side"] == "buy" and quantity * price + fee > free_cash + own_reserve:
            _transition_order(updated, order, status="rejected", timestamp=timestamp, reason="insufficient_cash_after_gap")
            continue
        fill_id = f"fill:{order['order_id']}:{timestamp}"
        updated = append_fill(
            updated,
            fill_id=fill_id,
            timestamp=timestamp,
            decision_id=str(order["decision_id"]),
            order_id=str(order["order_id"]),
            symbol=symbol,
            side=str(order["side"]),
            quantity=quantity,
            price=price,
            fee_usdt=fee,
        )
        order = next(item for item in updated["orders"] if item["order_id"] == order["order_id"])
        _transition_order(
            updated,
            order,
            status="filled",
            timestamp=timestamp,
            reason="candle_triggered",
        )
        order["fill_id"] = fill_id
        order["filled_at"] = timestamp
        order["filled_price"] = decimal_text(price)
        order["fee_usdt"] = decimal_text(fee)

    available_resources(updated)
    return updated
