import pandas as pd
import pytest

from lab_archive import PRICE_COLS, import_stooq, refresh_prices
from lab_daily import run


def test_intraday_row_does_not_publish_or_prevent_a_final_retry(tmp_path, monkeypatch):
    path = tmp_path / "prices.parquet"
    rows = pd.DataFrame([["2024-11-29", "SPY", "2024-11-29T17:59:59Z", 100, 101, 99, 100, 1000]],
                        columns=["date", "symbol", "observed_at", *PRICE_COLS])
    rows.to_parquet(path)
    config = {"symbols": ["SPY"], "commission_bps": 1, "slippage_bps": 5}
    now = pd.Timestamp("2024-11-29T19:00Z")  # XNYS closed early at 18:00 UTC.
    output = tmp_path / "out"
    monkeypatch.setattr("lab_daily.make_forecasts", lambda rows, session: ([], {"spy": ["SPY"]}))
    with pytest.raises(ValueError, match="No complete bars"):
        run(tmp_path, output, config, now)
    assert not output.exists()
    rows.assign(observed_at="2024-11-29T18:01:00Z").to_parquet(path)
    assert run(tmp_path, output, config, now)["latest"]["session"] == "2024-11-29"


def test_reimport_repairs_legacy_stooq_rows_for_historical_smoke(tmp_path, monkeypatch):
    source = tmp_path / "gone.us.csv"
    source.write_text("Date,Open,High,Low,Close,Volume\n20241127,9,11,8,10,400\n"
                      "20241129,10,12,9,11,500\n20241202,11,13,10,12,600\n")
    start = "2024-11-29"
    prices = tmp_path / "prices.parquet"
    legacy = import_stooq(tmp_path, ["GONE"], "2024-11-27")
    legacy.loc[legacy.date < start, ["source", "close"]] = ["yfinance", 9]
    legacy.to_parquet(prices)
    config = {"symbols": ["GONE"], "commission_bps": 1, "slippage_bps": 5}
    now = pd.Timestamp("2024-12-03T22:00Z")
    output = tmp_path / "smoke"
    monkeypatch.setattr("lab_daily.make_forecasts", lambda rows, session: ([], {"agent": ["GONE"]}))
    monkeypatch.setattr("lab_archive.yf.download", lambda *args, **kwargs: pd.DataFrame())

    refresh_prices(tmp_path, ["GONE"], "2024-11-27", tmp_path)

    assert pd.read_parquet(prices).close.tolist() == [9, 11, 12]
    run(tmp_path, output, config, now, session=start)
    state = run(tmp_path, output, config, now, session="2024-12-02")
    assert state["mode"] == "offline_smoke"
    assert state["ledger"][0]["agents"]["agent"]["picks"] == ["GONE"]
    first_observations = pd.read_parquet(prices).observed_at.tolist()
    refresh_prices(tmp_path, ["GONE"], "2024-11-27", tmp_path)
    assert pd.read_parquet(prices).observed_at.tolist() == first_observations
