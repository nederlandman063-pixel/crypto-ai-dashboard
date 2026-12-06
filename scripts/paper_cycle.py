"""Daily virtual trading cycle using the published market snapshot."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

import requests

from paper_broker import cancel_order, create_order, process_candle
from paper_risk import assess_order
from paper_trading import PaperTradingError, atomic_write_document, calculate_snapshot, decimal_value, load_document

ROOT = Path(__file__).resolve().parents[1]
KLINES_URL = "https://data-api.binance.vision/api/v3/klines"
ALLOWED_ACTIONS = {"BUY", "SELL", "HOLD"}


def parse_proposal(raw: Any, allowed_symbols: list[str]) -> dict[str, str]:
    """Accept a deliberately small machine-action schema."""

    if isinstance(raw, str):
        raw = json.loads(raw)
    if not isinstance(raw, dict) or set(raw) != {"action", "symbol", "quantity", "reason"}:
        raise PaperTradingError("Proposal must have exactly action, symbol, quantity, reason")
    action = raw["action"]
    if action not in ALLOWED_ACTIONS:
        raise PaperTradingError("Unsupported proposal action")
    if not isinstance(raw["reason"], str) or not 10 <= len(raw["reason"]) <= 500:
        raise PaperTradingError("Proposal reason must be 10–500 characters")
    if action == "HOLD":
        if raw["symbol"] is not None or raw["quantity"] is not None:
            raise PaperTradingError("HOLD must have null symbol and quantity")
        return raw
    if raw["symbol"] not in allowed_symbols:
        raise PaperTradingError("Proposal symbol is not allowed")
    amount = decimal_value(raw["quantity"], "proposal quantity")
    if amount <= 0 or amount.as_tuple().exponent < -8:
        raise PaperTradingError("Proposal quantity must be positive with at most 8 decimals")
    return {**raw, "quantity": str(amount)}


def propose_with_gemini(context: Mapping[str, Any], api_key: str) -> dict[str, Any]:
    if not api_key:
        raise PaperTradingError("GEMINI_API_KEY is missing")
    from google import genai
    from google.genai import types

    client = genai.Client(vertexai=True, api_key=api_key,
                          http_options=types.HttpOptions(api_version="v1beta1"))
    response = client.models.generate_content(
        model="gemini-3.8-flash",
        contents=json.dumps(context, ensure_ascii=False, default=str),
        config=types.GenerateContentConfig(
            system_instruction=(
                "Вы управляете только виртуальным Spot-счётом. Ответьте исключительно JSON "
                "с ключами action, symbol, quantity, reason. action: BUY, SELL либо HOLD. "
                "Для HOLD symbol и quantity равны null. reason пишите по-русски. "
                "Максимум одна новая сделка за день; при сомнении выберите HOLD. "
                "Используйте только входные цены и позиции; не придумывайте новости и сигналы."
            ),
            response_mime_type="application/json",
        ),
    )
    return json.loads(response.text)


def fetch_closed_candles(symbol: str, start: datetime, end: datetime) -> list[dict[str, str]]:
    """Fetch complete minute Spot candles, paging without gaps or look-ahead."""

    if end <= start:
        return []
    if end - start > timedelta(hours=48):
        raise PaperTradingError("Open order replay exceeds the 48-hour candle window")
    minute_ms = 60_000
    cursor = ((int(start.timestamp() * 1000) + minute_ms - 1) // minute_ms) * minute_ms
    end_ms = int(end.timestamp() * 1000)
    last_complete_open = ((end_ms + 1) // minute_ms) * minute_ms - minute_ms
    candles = []
    while cursor <= last_complete_open:
        response = requests.get(KLINES_URL, params={"symbol": symbol, "interval": "1m",
            "startTime": cursor, "endTime": end_ms, "limit": 1000}, timeout=(5, 20))
        response.raise_for_status()
        rows = response.json()
        if not isinstance(rows, list) or not rows:
            raise PaperTradingError("Binance minute candle history has a gap")
        for row in rows:
            if not isinstance(row, list) or len(row) < 7:
                raise PaperTradingError("Binance candle row is malformed")
            opened = int(row[0])
            if opened != cursor or int(row[6]) != opened + minute_ms - 1:
                raise PaperTradingError("Binance minute candle history is not contiguous")
            if int(row[6]) > end_ms:
                return candles
            candles.append({"timestamp": datetime.fromtimestamp(opened / 1000, timezone.utc).isoformat(),
                            "open": row[1], "high": row[2], "low": row[3], "close": row[4]})
            cursor += minute_ms
            if cursor > last_complete_open:
                break
    return candles


def run_cycle(
    account: Mapping[str, Any], config: Mapping[str, Any], market: Mapping[str, Any],
    *, now: datetime, proposer: Callable[[Mapping[str, Any]], Any],
    candle_fetcher: Callable[[str, datetime, datetime], list[dict[str, str]]],
    analysis: str = "",
) -> dict[str, Any]:
    """Return a new account. Repeated UTC dates do not create new decisions."""

    if now.tzinfo is None:
        raise PaperTradingError("Cycle time must have timezone")
    cycle_date = now.astimezone(timezone.utc).date().isoformat()
    if any(item.get("cycle_date") == cycle_date for item in account["decisions"]):
        return json.loads(json.dumps(account))
    as_of = datetime.fromisoformat(market["as_of"].replace("Z", "+00:00"))
    if as_of.tzinfo is None or now - as_of > timedelta(hours=3) or as_of > now + timedelta(minutes=5):
        raise PaperTradingError("Market snapshot is stale or from the future")
    prices = {symbol: data["last"] for symbol, data in market["markets"].items()}
    updated = json.loads(json.dumps(account))
    # Replay only complete, factual candles. A failed fetch stops this cycle
    # before any new decision is persisted.
    for order in list(updated["orders"]):
        if order.get("status") != "open":
            continue
        start = datetime.fromisoformat(order["created_at"].replace("Z", "+00:00"))
        if now - start > timedelta(hours=48):
            updated = cancel_order(updated, order_id=order["order_id"],
                timestamp=now.isoformat(), reason="candle_history_gap_unverifiable")
            continue
        candles = candle_fetcher(order["symbol"], start, now)
        for candle in candles:
            updated = process_candle(updated, config, symbol=order["symbol"], candle=candle)

    account_view = calculate_snapshot(updated, mark_prices=prices)
    nav = account_view.nav
    history = updated.get("nav_history", [])
    peak = max([decimal_value(point["nav"], "nav history") for point in history] + [nav])
    # Compare with the last recorded daily NAV. Using the freshly marked NAV
    # here would make the daily-loss guard permanently see a zero loss.
    day_start = decimal_value(history[-1]["nav"], "previous daily NAV") if history else nav
    context = {"date": cycle_date, "markets": market["markets"],
               "fear_greed": market.get("fear_greed"), "cash": str(account_view.cash),
               "nav": str(nav), "positions": {asset: str(p.quantity) for asset, p in account_view.positions.items()},
               "risk": config["risk"], "analytical_report": analysis[:12000]}
    try:
        proposal = parse_proposal(proposer(context), config["allowed_symbols"])
    except Exception as exc:
        proposal = {"action": "HOLD", "symbol": None, "quantity": None,
                    "reason": f"Ошибка предложения стратегии: {str(exc)[:200]}"}
    reasons = assess_order(updated, config, proposal, prices,
                           day_start_nav=day_start, peak_nav=peak)
    decision_id = f"paper-v1:{cycle_date}"
    decision = {"decision_id": decision_id, "cycle_date": cycle_date,
                "created_at": now.isoformat(), "proposal": proposal,
                "status": "rejected" if reasons else ("hold" if proposal["action"] == "HOLD" else "approved"),
                "reason_codes": reasons, "market_as_of": market["as_of"], "nav_before": str(nav)}
    if decision["status"] == "approved" and config["mode"] == "paper":
        symbol = proposal["symbol"]
        updated = create_order(updated, config, order_id=f"order:{decision_id}",
            decision_id=decision_id, timestamp=now.isoformat(), symbol=symbol,
            side=proposal["action"].lower(), order_type="market",
            quantity=proposal["quantity"], reference_price=prices[symbol],
            expires_at=(now + timedelta(hours=24)).isoformat())
    elif decision["status"] == "approved":
        decision["status"] = "shadow_approved"
    updated["decisions"].append(decision)
    updated.setdefault("nav_history", []).append({"date": cycle_date, "timestamp": now.isoformat(), "nav": str(nav)})
    calculate_snapshot(updated)
    return updated


def main() -> int:
    account_path = ROOT / "data" / "paper_account.json"
    account = load_document(account_path)
    config = json.loads((ROOT / "data" / "paper_config.json").read_text())
    reports = json.loads((ROOT / "data" / "reports.json").read_text())["reports"]
    market = reports[0]["market_snapshot"]
    updated = run_cycle(account, config, market, now=datetime.now(timezone.utc),
        proposer=lambda context: propose_with_gemini(context, os.environ.get("GEMINI_API_KEY", "")),
        candle_fetcher=fetch_closed_candles, analysis=reports[0].get("content", ""))
    if updated != account:
        atomic_write_document(account_path, updated)
    print(f"Paper cycle: {updated['decisions'][-1]['status'] if updated['decisions'] else 'unchanged'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
