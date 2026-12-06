"""Deterministic veto of proposed virtual Spot trades."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Mapping

from paper_broker import available_resources
from paper_trading import ZERO, PaperTradingError, calculate_snapshot, decimal_value


def assess_order(
    document: Mapping[str, Any],
    config: Mapping[str, Any],
    proposal: Mapping[str, Any],
    prices: Mapping[str, Any],
    *,
    day_start_nav: Any,
    peak_nav: Any,
) -> list[str]:
    """Return stable rejection codes; an empty list approves the proposal."""

    reasons: list[str] = []
    if config.get("kill_switch") is not False:
        reasons.append("KILL_SWITCH")
    if proposal.get("action") == "HOLD":
        return reasons
    symbol = proposal.get("symbol")
    side = proposal.get("action")
    if symbol not in config.get("allowed_symbols", []) or side not in {"BUY", "SELL"}:
        return reasons + ["INVALID_PROPOSAL"]
    try:
        quantity = decimal_value(proposal.get("quantity"), "quantity")
        price = decimal_value(prices[symbol], "market price")
        if quantity <= ZERO or price <= ZERO:
            raise PaperTradingError("positive quantity and price required")
        marks = {key: prices[key] for key in prices}
        account = calculate_snapshot(document, mark_prices=marks)
        nav = account.nav
        if nav is None or nav <= ZERO:
            raise PaperTradingError("NAV must be positive")
        start = decimal_value(day_start_nav, "day_start_nav")
        peak = decimal_value(peak_nav, "peak_nav")
        rules = config["risk"]
        fee_rate = decimal_value(config["execution"]["fee_rate"], "fee_rate")
        slippage = decimal_value(config["execution"]["market_slippage_rate"], "slippage")
        free_cash, free_assets = available_resources(document)
        value = quantity * price
        asset = symbol.removesuffix("USDT")
        current_value = account.positions[asset].quantity * price if asset in account.positions else ZERO
        crypto_value = nav - account.cash
        if side == "BUY":
            if start > ZERO and (start - nav) / start >= decimal_value(rules["max_daily_loss_nav_ratio"], "daily loss"):
                reasons.append("DAILY_LOSS_LIMIT")
            if peak > ZERO and (peak - nav) / peak >= decimal_value(rules["max_drawdown_ratio"], "drawdown"):
                reasons.append("DRAWDOWN_LIMIT")
            worst_cost = value * (Decimal("1") + slippage) * (Decimal("1") + fee_rate)
            if value / nav > decimal_value(rules["max_new_position_nav_ratio"], "new position limit"):
                reasons.append("NEW_POSITION_LIMIT")
            if (current_value + value) / nav > decimal_value(rules["max_asset_nav_ratio"], "asset limit"):
                reasons.append("ASSET_CONCENTRATION")
            if (crypto_value + value) / nav > decimal_value(rules["max_crypto_nav_ratio"], "crypto limit"):
                reasons.append("CRYPTO_EXPOSURE")
            if account.cash - worst_cost < nav * decimal_value(rules["min_cash_nav_ratio"], "cash limit"):
                reasons.append("CASH_RESERVE")
            if worst_cost > free_cash:
                reasons.append("INSUFFICIENT_FREE_CASH")
        elif quantity > free_assets.get(asset, ZERO):
            reasons.append("INSUFFICIENT_FREE_ASSET")
    except (KeyError, TypeError, PaperTradingError):
        reasons.append("INVALID_INPUT")
    return reasons
