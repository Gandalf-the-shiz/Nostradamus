import pandas as pd
import pytest

from lab_archive import PRICE_COLS, clean_prices, refresh_prices


def test_adjusted_overlap_rebuilds_older_rows_before_merging(tmp_path, monkeypatch):
    dates = pd.to_datetime(["2024-01-02", "2024-01-16", "2024-01-17"])
    old = pd.DataFrame([[100] * 4 + [1000], [104] * 4 + [1000]], columns=PRICE_COLS, index=dates[:2])
    clean_prices(old, "ABC", "yfinance").to_parquet(tmp_path / "prices.parquet")
    new = pd.DataFrame([[50] * 4 + [1000], [52] * 4 + [1000], [53] * 4 + [1000]],
                       columns=PRICE_COLS, index=dates)
    starts = []

    def download(tickers, *, start, **kwargs):
        starts.append(start)
        return new.loc[start:]

    monkeypatch.setattr("lab_archive.yf.download", download)
    refresh_prices(tmp_path, ["ABC"], "2024-01-02", None)
    assert starts == ["2024-01-09", "2024-01-02"]
    assert pd.read_parquet(tmp_path / "prices.parquet").close.tolist() == [50, 52, 53]


@pytest.mark.parametrize("has_full_history", [True, False])
def test_stooq_adjustment_rebuilds_full_history_or_keeps_existing_rows(tmp_path, monkeypatch, has_full_history):
    dates = pd.to_datetime(["2024-01-02", "2024-01-16"])
    old = pd.DataFrame([[100] * 4 + [1000], [104] * 4 + [1000]], columns=PRICE_COLS, index=dates)
    path = tmp_path / "prices.parquet"
    clean_prices(old, "ABC", "stooq").to_parquet(path)
    folder = tmp_path / "stooq"
    folder.mkdir()
    source = folder / "abc.us.csv"
    source.write_text("Date,Open,High,Low,Close,Volume\n"
                      + ("20240102,50,50,50,50,1000\n" if has_full_history else "")
                      + "20240116,52,52,52,52,1000\n20240117,53,53,53,53,1000\n")
    monkeypatch.setattr("lab_archive.yf.download", lambda *args, **kwargs: pd.DataFrame())

    refresh_prices(tmp_path, ["ABC"], "2024-01-16", folder)

    prices = pd.read_parquet(path)
    assert prices.close.tolist() == ([50, 52, 53] if has_full_history else [100, 104])
