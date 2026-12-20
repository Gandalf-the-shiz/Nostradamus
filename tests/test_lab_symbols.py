import pandas as pd

from lab_archive import PRICE_COLS
from lab_daily import run as daily
from lab_replay import run as replay


def test_dotted_symbol_uses_same_archive_key_in_daily_and_replay(tmp_path, monkeypatch):
    dates = ["2022-01-03", "2022-01-04", "2022-01-05", "2022-01-06", "2022-01-07"]
    rows = pd.DataFrame([[d, "BRK-B", f"{d}T22:00:00Z", 100, 101, 99, 100, 1000] for d in dates],
                        columns=["date", "symbol", "observed_at", *PRICE_COLS])
    rows.to_parquet(tmp_path / "prices.parquet")
    config = {"symbols": ["brk.b"], "variants": [{"strategy": "buy_hold", "symbol": "BRK.B"}],
              "train_sessions": 1, "test_sessions": 1, "purge_sessions": 1, "embargo_sessions": 0,
              "commission_bps": 1, "slippage_bps": 5, "min_net_sharpe": 0, "min_dsr": 0.95}
    monkeypatch.setattr("lab_daily.make_forecasts", lambda bars, session: ([], {"agent": sorted(set(bars.symbol))}))
    state = daily(tmp_path, tmp_path / "out", config, pd.Timestamp("2022-01-07T23:00Z"))
    assert state["latest"]["picks"]["agent"] == ["BRK-B"]
    result, = replay(tmp_path, tmp_path / "journal", config)
    assert "metrics" in result and result["variant"]["symbol"] == "BRK-B"
