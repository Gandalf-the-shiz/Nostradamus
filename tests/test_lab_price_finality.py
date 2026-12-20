import pandas as pd
import pytest

from lab_archive import PRICE_COLS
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
