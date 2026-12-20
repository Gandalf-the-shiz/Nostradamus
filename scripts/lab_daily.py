"""Score the latest complete session, then settle prior paper picks at the next open/close."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
from pathlib import Path

import exchange_calendars as xcals
import pandas as pd

from generate_live_predictions import predict_entries
from intelligence.tradeable_universe import is_tradeable, profile_from_candles
from lab_archive import (
    DEFAULT_ARCHIVE, DEFAULT_CONFIG, DEFAULT_PAPER_LEDGER, PRICE_COLS, latest_completed_session, normalize_symbols,
    pending_symbols, read_config,
)

DEFAULT_OUTPUT = DEFAULT_PAPER_LEDGER.parent
STARTING_CASH = 20.0


def final_session_rows(rows: pd.DataFrame, session: str, calendar) -> pd.DataFrame:
    rows = rows[rows.date == session]
    if "observed_at" not in rows:
        return rows.iloc[:0]
    observed = pd.to_datetime(rows.observed_at, utc=True, format="ISO8601", errors="coerce")
    return rows.loc[observed >= calendar.session_close(session)]


def load_prices(archive: Path, symbols: list[str], session: str, calendar, pending: set[str]) -> pd.DataFrame:
    rows = pd.read_parquet(archive / "prices.parquet",
                           filters=[("date", "<=", session), ("symbol", "in", sorted(set(symbols) | pending))])
    final = final_session_rows(rows, session, calendar)
    present = set(final.symbol)
    if missing := sorted(set(symbols) - present):
        raise ValueError(f"No complete bars for {session}: {', '.join(missing)}; refresh after market close")
    return pd.concat([rows[rows.date < session], final], ignore_index=True)


def make_forecasts(rows: pd.DataFrame, session: str) -> tuple[list[dict], dict[str, list[str]]]:
    entries, momentum = [], []
    for symbol, history in rows.groupby("symbol"):
        tail = history.sort_values("date").tail(252)
        candles = tail[["date", *PRICE_COLS]].to_dict("records")
        profile = profile_from_candles(candles)
        ok, _ = is_tradeable(symbol, close=profile.get("close"), adv_20=profile.get("adv_20"),
                             vol_20=profile.get("vol_20"))
        if not ok:
            continue
        entries.append({"symbol": symbol, "candles": candles})
        if len(tail) >= 21:
            momentum.append((symbol, float(tail.close.iloc[-1] / tail.close.iloc[-21] - 1)))
    if not entries:
        raise ValueError("No tradeable names remain in the configured panel")
    predictions = predict_entries(entries, use_overlays=False)
    predictions = predictions[predictions.date == session].sort_values(
        ["pred_proba_up", "symbol"], ascending=[False, True]
    )
    if predictions.empty:
        raise ValueError(f"No v3 scores for the completed session {session}")
    v3_picks = predictions.loc[predictions.pred_proba_up > 0.5, "symbol"].head(2).tolist()
    momentum_picks = [sym for sym, ret in sorted(momentum, key=lambda row: (-row[1], row[0])) if ret > 0][:2]
    return predictions.to_dict("records"), {"v3_long": v3_picks, "momentum_20": momentum_picks,
                                            "spy": ["SPY"] if "SPY" in set(rows.symbol) else [],
                                            "cash": []}


def settle(latest: dict, rows: pd.DataFrame, calendar, equity: dict) -> dict:
    next_session = calendar.next_session(latest["session"]).date().isoformat()
    marks = rows[rows.date == next_session].set_index("symbol")
    cost = latest["cost_bps"] / 10000
    agents = {}
    for agent, picks in latest["picks"].items():
        symbols = normalize_symbols(picks)
        if missing := sorted(set(symbols) - set(marks.index)):
            raise ValueError(f"Missing exact next-session marks ({next_session}): {', '.join(missing)}")
        per_symbol = {}
        for sym in symbols:
            entry, exit = float(marks.at[sym, "open"]), float(marks.at[sym, "close"])
            if not (math.isfinite(entry) and math.isfinite(exit) and entry > 0 and exit > 0):
                raise ValueError(f"Invalid next-session mark for {sym} on {next_session}")
            per_symbol[sym] = (exit / entry) * (1 - cost) ** 2 - 1
        ret = sum(per_symbol.values()) / len(symbols) if symbols else 0.0
        new_equity = equity.get(agent, STARTING_CASH) * (1 + ret)
        agents[agent] = {"picks": symbols, "net_return": ret, "equity": new_equity, "symbol_returns": per_symbol}
    return {"signal_session": latest["session"], "execution_session": next_session, "agents": agents}


def run(archive: Path, output: Path, config: dict, now: pd.Timestamp, session: str | None = None) -> dict:
    calendar = xcals.get_calendar("XNYS")
    completed = latest_completed_session(calendar, now)
    if session and (session > completed or not calendar.is_session(session)):
        raise ValueError("Smoke session must be a completed XNYS session")
    mode = "offline_smoke" if session else "paper"
    session = session or completed
    path = output / "paper.json"
    state = read_config(path) if path.exists() else {"mode": mode, "orders_enabled": False, "ledger": [], "equity": {}}
    if state["mode"] != mode:
        raise ValueError("Keep historical smoke output separate from the paper ledger")
    previous = state.get("latest")
    if previous and session == previous["session"]:
        print(f"[paper] {session}: already scored; no changes")
        return state
    if previous and session < previous["session"]:
        raise ValueError("Refusing to write an older signal over the latest one")
    if mode == "paper" and now >= calendar.session_open(calendar.next_session(session)):
        raise ValueError("Next session already opened; refusing to publish a late signal")
    commission, slippage = config["commission_bps"], config["slippage_bps"]
    if min(commission, slippage) < 0 or commission + slippage >= 10000:
        raise ValueError("Invalid per-side transaction costs")
    symbols = normalize_symbols(config["symbols"])
    bars = load_prices(archive, symbols, session, calendar, pending_symbols(previous or {}))
    # Only already-published signals can settle. No backfilled orders for missed runs.
    if previous:
        settlement_session = calendar.next_session(previous["session"]).date().isoformat()
        settled = settle(previous, final_session_rows(bars, settlement_session, calendar), calendar, state["equity"])
        state["ledger"].append(settled)
        state["equity"] = {agent: row["equity"] for agent, row in settled["agents"].items()}
    forecasts, picks = make_forecasts(bars[bars.symbol.isin(symbols)], session)
    state["latest"] = {
        "session": session, "generated_at": now.isoformat(), "predictions": forecasts, "picks": picks,
        "cost_bps": commission + slippage, "model": "predictor-v3", "overlays": "zero_imputed",
    }
    output.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    tmp.replace(path)
    print(f"[paper] {session}: {len(forecasts)} forecasts, {len(picks)} paper agents, {len(state['ledger'])} settled sessions")
    return state


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, default=DEFAULT_ARCHIVE)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--session", metavar="YYYY-MM-DD", help="historical smoke only; requires a separate output path")
    args = parser.parse_args()
    if args.session and args.output.resolve() == DEFAULT_OUTPUT.resolve():
        parser.error("historical smoke requires a separate --output path")
    try:
        run(args.archive, args.output, read_config(args.config), pd.Timestamp(datetime.now(timezone.utc)), args.session)
    except (ValueError, FileNotFoundError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
