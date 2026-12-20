from types import SimpleNamespace

import pandas as pd

from lab_archive import PRICE_COLS, refresh_macro, refresh_prices


def test_earlier_archive_start_backfills_prices_and_macro_once(tmp_path, monkeypatch):
    dates = pd.to_datetime(["2024-01-04", "2024-02-01", "2024-04-16", "2024-04-17"])
    prices = pd.DataFrame([[10] * 5] * len(dates), columns=PRICE_COLS, index=dates)
    price_starts, macro_starts = [], []

    def download(tickers, *, start, **kwargs):
        price_starts.append(start)
        return prices.loc[start:]

    def fred(url, *, params, timeout):
        macro_starts.append(params["cosd"])
        return SimpleNamespace(raise_for_status=lambda: None, text="observation_date,DFF\n" + "".join(
            f"{d.date()},5\n" for d in dates if d.date().isoformat() >= params["cosd"]
        ))

    monkeypatch.setattr("lab_archive.yf.download", download)
    for start in ("2024-04-01", "2024-01-01", "2024-01-01"):
        refresh_prices(tmp_path, ["ABC"], start, None)
        refresh_macro(tmp_path, ["DFF"], start, SimpleNamespace(get=fred))
    assert price_starts == ["2024-04-01", "2024-01-01", "2024-04-10"]
    assert macro_starts == ["2024-04-01", "2024-01-01", "2024-01-18"]
    for file in ("prices.parquet", "macro.parquet"):
        assert pd.read_parquet(tmp_path / file).date.min() == "2024-01-04"
