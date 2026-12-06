"""Auditable performance measures for the isolated virtual account."""

from __future__ import annotations

from decimal import Decimal
from math import sqrt
from statistics import pstdev
from typing import Any, Mapping

from paper_trading import calculate_snapshot, decimal_text, decimal_value


def calculate_metrics(
    account: Mapping[str, Any], reports: list[Mapping[str, Any]],
    current_nav: Decimal,
) -> dict[str, Any]:
    """Compare recorded daily NAV with BTC hold and unchanged USDT cash.

    Volatility ratios use daily close-to-close returns, a zero risk-free rate,
    and sqrt(365) annualisation. They are withheld until 30 observations.
    """

    history = account.get("nav_history", [])
    starting_capital = decimal_value(account["events"][0]["amount"], "opening balance")
    navs = [starting_capital] + [decimal_value(point["nav"], "daily NAV") for point in history]
    navs[-1] = current_nav if history else starting_capital
    peak = navs[0]
    max_drawdown = Decimal(0)
    for nav in navs:
        peak = max(peak, nav)
        max_drawdown = max(max_drawdown, (peak - nav) / peak)

    daily_returns = [float(after / before - 1) for before, after in zip(navs, navs[1:]) if before > 0]
    sharpe = sortino = volatility_annualized = None
    if len(daily_returns) >= 30:
        mean = sum(daily_returns) / len(daily_returns)
        volatility = pstdev(daily_returns)
        downside = sqrt(sum(min(value, 0) ** 2 for value in daily_returns) / len(daily_returns))
        volatility_annualized = round(sqrt(365) * volatility, 6)
        sharpe = round(sqrt(365) * mean / volatility, 3) if volatility else None
        sortino = round(sqrt(365) * mean / downside, 3) if downside else None

    prices_by_date = {}
    for report in reports:
        price = report.get("market_snapshot", {}).get("markets", {}).get("BTCUSDT", {}).get("last")
        if price is not None:
            prices_by_date[report["date"]] = decimal_value(price, "BTC benchmark price")
    first_price = prices_by_date.get(history[0]["date"]) if history else None
    last_price = prices_by_date.get(history[-1]["date"]) if history else None
    btc_return = decimal_text(last_price / first_price - 1) if first_price and last_price else None

    # Count realized winning/losing exits from immutable ledger prefixes.
    wins = losses = 0
    gross_profit = gross_loss = Decimal(0)
    prior_realized = Decimal(0)
    prefix = {**account, "events": []}
    for event in account["events"]:
        prefix["events"] = [*prefix["events"], event]
        if event["event_type"] != "fill" or event["side"] != "sell":
            continue
        realized = calculate_snapshot(prefix).realized_pnl
        delta = realized - prior_realized
        prior_realized = realized
        if delta > 0:
            wins += 1
            gross_profit += delta
        elif delta < 0:
            losses += 1
            gross_loss -= delta

    evaluated_exits = wins + losses
    snapshot = calculate_snapshot(account)
    return {
        "observations": len(history),
        "total_return": decimal_text(current_nav / starting_capital - 1),
        "btc_hold_return": btc_return,
        "cash_hold_return": "0",
        "max_drawdown": decimal_text(max_drawdown),
        "volatility_annualized": volatility_annualized,
        "sharpe": sharpe,
        "sortino": sortino,
        "win_rate": decimal_text(Decimal(wins) / evaluated_exits) if evaluated_exits else None,
        "profit_factor": decimal_text(gross_profit / gross_loss) if gross_loss else None,
        "evaluated_exits": evaluated_exits,
        "turnover_usdt": decimal_text(snapshot.turnover),
        "fees_usdt": decimal_text(snapshot.fees_paid),
    }
