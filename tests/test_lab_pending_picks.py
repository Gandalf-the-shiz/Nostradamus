import json
import sys

import pandas as pd

from lab_archive import PRICE_COLS, main as update_archive
from lab_daily import run


def test_removed_watchlist_symbol_settles_without_entering_new_forecasts(tmp_path, monkeypatch):
    rows = pd.DataFrame([
        ["2024-11-27", "SPY", "2024-11-27T22:00:00Z", 100, 101, 99, 100, 1000],
        ["2024-11-29", "SPY", "2024-11-29T19:00:00Z", 100, 103, 99, 102, 1000],
        ["2024-11-29", "AAPL", "2024-11-29T19:00:00Z", 100, 101, 99, 100, 1000],
    ], columns=["date", "symbol", "observed_at", *PRICE_COLS])
    rows.to_parquet(tmp_path / "prices.parquet")
    config = {"symbols": ["SPY"], "commission_bps": 1, "slippage_bps": 5}
    output = tmp_path / "out"
    seen = []

    def forecast(bars, session):
        names = sorted(set(bars.symbol))
        seen.append(names)
        return [], {"agent": names}

    monkeypatch.setattr("lab_daily.make_forecasts", forecast)
    run(tmp_path, output, config, pd.Timestamp("2024-11-27T23:00Z"))
    state = run(tmp_path, output, dict(config, symbols=["AAPL"]), pd.Timestamp("2024-11-29T20:00Z"))
    assert seen == [["SPY"], ["AAPL"]]
    assert state["ledger"][0]["agents"]["agent"]["picks"] == ["SPY"]


def test_archive_updates_symbols_still_needed_by_paper_ledger(tmp_path, monkeypatch):
    ledger = tmp_path / "paper.json"
    ledger.write_text(json.dumps({"latest": {"picks": {"agent": ["SPY"]}}}))
    monkeypatch.setattr(sys, "argv", ["lab_archive.py", "--archive", str(tmp_path),
                                     "--paper-ledger", str(ledger), "--symbols", "AAPL", "--prices-only"])
    requested = []

    def fake_refresh(root, symbols, start, stooq_folder):
        requested.extend(symbols)
        return 0

    monkeypatch.setattr("lab_archive.refresh_prices", fake_refresh)
    update_archive()
    assert requested == ["AAPL", "SPY"]
