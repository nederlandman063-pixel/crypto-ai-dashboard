"""Copy source JSON data into the static public artifact."""

from __future__ import annotations

import json
import shutil
from decimal import Decimal
from pathlib import Path

from paper_trading import calculate_snapshot, decimal_text
from paper_metrics import calculate_metrics

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "data"
DESTINATION = ROOT / "public" / "data"


def main() -> int:
    DESTINATION.mkdir(parents=True, exist_ok=True)
    for name in ("reports.json", "state.json", "paper_account.json", "paper_config.json"):
        source = SOURCE / name
        with source.open("r", encoding="utf-8") as handle:
            json.load(handle)
        shutil.copy2(source, DESTINATION / name)
        print(f"Copied {source.relative_to(ROOT)} -> {(DESTINATION / name).relative_to(ROOT)}")
    reports = json.loads((SOURCE / "reports.json").read_text(encoding="utf-8"))["reports"]
    account = json.loads((SOURCE / "paper_account.json").read_text(encoding="utf-8"))
    config = json.loads((SOURCE / "paper_config.json").read_text(encoding="utf-8"))
    market = reports[0]["market_snapshot"]
    prices = {symbol: item["last"] for symbol, item in market["markets"].items()}
    summary = calculate_snapshot(account, mark_prices=prices)
    btc_by_date = {report["date"]: report.get("market_snapshot", {}).get("markets", {}).get("BTCUSDT", {}).get("last")
                   for report in reports}
    history = account.get("nav_history", [])[-90:]
    first_btc = Decimal(str(btc_by_date[history[0]["date"]])) if history and btc_by_date.get(history[0]["date"]) else None
    output = {
        "mode": config["mode"], "as_of": market["as_of"],
        "cash": decimal_text(summary.cash), "nav": decimal_text(summary.nav),
        "realized_pnl": decimal_text(summary.realized_pnl),
        "unrealized_pnl": decimal_text(summary.unrealized_pnl),
        "fees_paid": decimal_text(summary.fees_paid),
        "positions": [{"asset": asset, "quantity": decimal_text(position.quantity),
                       "average_cost": decimal_text(position.average_cost),
                       "mark_price": str(prices[f"{asset}USDT"]),
                       "value": decimal_text(position.quantity *
                           Decimal(str(prices[f"{asset}USDT"]))) }
                      for asset, position in summary.positions.items()],
        "orders": account["orders"][-20:], "decisions": account["decisions"][-20:],
        "total_fills": sum(event["event_type"] == "fill" for event in account["events"]),
        "nav_history": [{**point, "btc_hold_nav": decimal_text(Decimal(str(config["starting_capital"])) *
            Decimal(str(btc_by_date[point["date"]])) / first_btc)
            if first_btc and btc_by_date.get(point["date"]) else None} for point in history],
        "performance": calculate_metrics(account, reports, summary.nav),
    }
    (DESTINATION / "paper_snapshot.json").write_text(
        json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
