import pandas as pd

from lab_archive import gdelt_rows, import_stooq, merge_table, read_table, rss_rows, sec_rows


def test_archive_is_incremental_and_imports_local_stooq(tmp_path):
    path = tmp_path / "gone.us.txt"
    path.write_text("<TICKER>,<DATE>,<OPEN>,<HIGH>,<LOW>,<CLOSE>,<VOL>,<VOLUME>\n"
                    "GONE.US,20240102,10,12,9,11,50,50\n")
    prices = import_stooq(tmp_path, ["GONE"], "2024-01-01")
    assert prices.loc[0, "symbol"] == "GONE"
    assert prices.loc[0, "date"] == "2024-01-02"
    dest = tmp_path / "prices.parquet"
    merge_table(dest, prices, ["symbol", "date"])
    merge_table(dest, prices.assign(close=12), ["symbol", "date"])
    assert read_table(dest).close.tolist() == [12]


def test_stooq_us_file_wins_even_when_bare_file_is_encountered_last(tmp_path, monkeypatch):
    us = tmp_path / "brk.b.us.txt"
    bare = tmp_path / "brk-b.csv"
    header = "Date,Open,High,Low,Close,Volume\n"
    us.write_text(header + "20240102,10,12,9,11,50\n20240103,11,13,10,12,55\n")
    bare.write_text(header + "20240103,21,23,20,22,55\n")
    monkeypatch.setattr(type(tmp_path), "rglob", lambda self, pattern: iter([us, bare]))
    prices = import_stooq(tmp_path, ["BRK.B"], "2024-01-01")
    assert prices.close.tolist() == [11, 12]


def test_sec_uses_acceptance_and_gdelt_does_not_invent_publication():
    edgar = sec_rows(
        {"acceptanceDateTime": ["2024-03-01T21:15:00Z", ""], "form": ["8-K", "8-K"],
         "accessionNumber": ["1-2-3", "4-5-6"], "primaryDocument": ["sample.htm", "missing.htm"],
         "filingDate": ["2024-02-29", "2024-03-01"]},
        "ABC", 1, "2024-03-01",
    )
    assert len(edgar) == 1
    assert edgar[0]["published_at"] == "2024-03-01T21:15:00+00:00"
    gdelt = gdelt_rows([{"seendate": "20240301T211500Z", "url": "https://example.com"}])
    assert gdelt[0]["published_at"] is None
    assert gdelt[0]["source_seen_at"] == "2024-03-01T21:15:00+00:00"


def test_rss_uses_publisher_timestamp_and_discards_undated_items():
    rows = rss_rows(b"""<rss><channel>
        <item><link>https://example.com/1</link><pubDate>Fri, 01 Mar 2024 16:15:00 -0500</pubDate></item>
        <item><link>https://example.com/2</link></item>
        </channel></rss>""", "2024-03-01")
    assert len(rows) == 1
    assert rows[0]["published_at"] == "2024-03-01T21:15:00+00:00"
