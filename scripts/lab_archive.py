"""Incremental daily OHLCV, macro snapshots, and timestamped event archives."""
from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import io
import json
import math
import os
from pathlib import Path
import re
import time
from urllib.parse import quote
from xml.etree import ElementTree

import exchange_calendars as xcals
import pandas as pd
import requests
import yfinance as yf

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ARCHIVE = ROOT / "data" / "lab_archive"
DEFAULT_CONFIG = ROOT / "config" / "zero-token-lab.json"
DEFAULT_PAPER_LEDGER = ROOT / "data" / "lab" / "paper.json"
PRICE_COLS = ["open", "high", "low", "close", "volume"]
SEC_FORMS = {"8-K", "10-K", "10-Q", "6-K", "20-F"}


def latest_completed_session(calendar, now: pd.Timestamp) -> str:
    local_date = now.tz_convert("America/New_York").date().isoformat()
    session = calendar.date_to_session(local_date, direction="previous")
    if calendar.session_close(session) > now:
        session = calendar.previous_session(session)
    return session.date().isoformat()


def read_config(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def normalize_symbol(symbol: str) -> str:
    return symbol.strip().upper().replace(".", "-")


def normalize_symbols(symbols) -> list[str]:
    return list(dict.fromkeys(key for symbol in symbols if (key := normalize_symbol(symbol))))


def pending_symbols(latest: dict) -> set[str]:
    return set(normalize_symbols(symbol for symbols in latest.get("picks", {}).values() for symbol in symbols))


def read_table(path: Path) -> pd.DataFrame:
    return pd.read_parquet(path) if path.exists() else pd.DataFrame()


def save_starts(path: Path, starts: dict, previous: dict) -> None:
    if starts == previous:
        return
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(starts, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def merge_table(path: Path, rows: pd.DataFrame, keys: list[str]) -> int:
    if rows.empty:
        return 0
    old = read_table(path)
    merged = pd.concat([old, rows], ignore_index=True) if not old.empty else rows
    merged = merged.drop_duplicates(keys, keep="last").sort_values(keys).reset_index(drop=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    merged.to_parquet(tmp, index=False, compression="zstd")
    tmp.replace(path)
    return len(rows)


def clean_prices(frame: pd.DataFrame, symbol: str, source: str) -> pd.DataFrame:
    frame = frame.rename(columns=str.lower).reindex(columns=PRICE_COLS).copy()
    frame["date"] = pd.to_datetime(frame.index, errors="coerce").strftime("%Y-%m-%d")
    for col in PRICE_COLS:
        frame[col] = pd.to_numeric(frame[col], errors="coerce")
    frame = frame.dropna(subset=["date", *PRICE_COLS])
    frame = frame[(frame[PRICE_COLS[:-1]] > 0).all(axis=1) & (frame.volume >= 0)]
    return frame.assign(symbol=symbol, source=source).reset_index(drop=True)


def import_stooq(folder: Path, symbols: list[str], start: str) -> pd.DataFrame:
    us_paths, bare_paths = {}, {}
    for path in sorted(folder.rglob("*")):
        if path.suffix.lower() not in {".csv", ".txt"}:
            continue
        stem = path.stem.upper()
        paths = us_paths if stem.endswith(".US") else bare_paths
        paths.setdefault(normalize_symbol(stem.removesuffix(".US")), path)
    parts = []
    for sym in normalize_symbols(symbols):
        path = us_paths.get(sym) or bare_paths.get(sym)
        if path is None:
            continue
        raw = pd.read_csv(path)
        raw = raw.rename(columns=lambda c: c.strip("<>").lower())
        if "volume" not in raw:
            raw = raw.rename(columns={"vol": "volume"})
        raw.index = pd.to_datetime(raw.pop("date").astype(str), errors="coerce")
        rows = clean_prices(raw, sym, "stooq")
        parts.append(rows[rows.date >= start])
    return pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()


def adjustment_changed(prior: pd.DataFrame, rows: pd.DataFrame) -> bool:
    overlap = prior[["date", "close"]].merge(rows[["date", "close"]], on="date")
    return any(not math.isclose(a, b, rel_tol=1e-5) for a, b in zip(overlap.close_x, overlap.close_y))


def refresh_prices(root: Path, symbols: list[str], start: str, stooq_folder: Path | None) -> int:
    symbols = normalize_symbols(symbols)
    path = root / "prices.parquet"
    old = read_table(path)
    calendar = xcals.get_calendar("XNYS")

    def finalized(rows: pd.DataFrame, observed: pd.Timestamp) -> pd.DataFrame:
        if rows.empty:
            return rows
        return rows.loc[rows.date <= latest_completed_session(calendar, observed)].assign(observed_at=observed.isoformat())

    if stooq_folder is not None:
        observed = pd.Timestamp.now(tz="UTC")
        local = finalized(import_stooq(stooq_folder, symbols, start), observed)
        if not old.empty and not local.empty:
            existing = dict(tuple(old.groupby("symbol")))
            imports = []
            for sym, rows in local.groupby("symbol"):
                if (prior := existing.get(sym)) is not None:
                    stooq = prior[prior.source == "stooq"]
                    protected = prior.source != "stooq"
                    if adjustment_changed(stooq, rows):
                        rebuild_from = min(start, stooq.date.min())
                        if rebuild_from < start:
                            rows = finalized(import_stooq(stooq_folder, [sym], rebuild_from), observed)
                        if not set(stooq.date).issubset(rows.date):
                            print(f"[archive] {sym}: incomplete adjusted Stooq rebuild; kept existing rows")
                            continue
                    elif "observed_at" in prior:
                        protected |= prior.observed_at.notna()
                    rows = rows.loc[~rows.date.isin(prior.loc[protected, "date"])]
                imports.append(rows)
            local = pd.concat(imports, ignore_index=True) if imports else pd.DataFrame()
        merge_table(path, local, ["symbol", "date"])
    yahoo = old[old.source == "yfinance"] if not old.empty else old
    priors = dict(tuple(yahoo.groupby("symbol"))) if not yahoo.empty else {}
    starts_path = root / "price-starts.json"
    old_starts = read_config(starts_path) if starts_path.exists() else {}
    starts = old_starts.copy()
    by_start = defaultdict(list)
    for sym in symbols:
        first = start
        if (prior := priors.get(sym)) is not None and start >= old_starts.get(sym, prior.date.min()):
            first = max(start, (date.fromisoformat(prior.date.max()) - timedelta(days=7)).isoformat())
        by_start[first].append(sym)

    def download(batch: list[str], first: str) -> dict[str, pd.DataFrame]:
        observed = pd.Timestamp.now(tz="UTC")
        raw = yf.download(batch, start=first, auto_adjust=True, group_by="ticker",
                          threads=False, progress=False, timeout=20)
        rows = {}
        for sym in batch:
            if isinstance(raw.columns, pd.MultiIndex):
                source = raw[sym] if sym in raw.columns.get_level_values(0) else pd.DataFrame()
            else:
                source = raw if len(batch) == 1 else pd.DataFrame()
            rows[sym] = finalized(clean_prices(source, sym, "yfinance"), observed)
        return rows

    parts = []
    for first, group in by_start.items():
        for i in range(0, len(group), 40):
            for sym, rows in download(group[i:i + 40], first).items():
                if rows.empty:
                    continue
                if (prior := priors.get(sym)) is not None:
                    if adjustment_changed(prior, rows):
                        rebuild_from = min(first, prior.date.min())
                        if rebuild_from < first:
                            rows = download([sym], rebuild_from)[sym]
                        if not set(prior.date).issubset(rows.date):
                            print(f"[archive] {sym}: incomplete adjusted-history rebuild; kept existing rows")
                            continue
                parts.append(rows)
                if first == start:
                    starts[sym] = min(start, old_starts.get(sym, start))
    if not parts and not path.exists():
        raise RuntimeError("No price rows obtained from the selected sources")
    count = merge_table(path, pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(), ["symbol", "date"])
    save_starts(starts_path, starts, old_starts)
    return count


def refresh_macro(root: Path, series: list[str], start: str, session: requests.Session) -> int:
    as_of = datetime.now(timezone.utc).isoformat()
    path = root / "macro.parquet"
    old = read_table(path)
    starts_path = root / "macro-starts.json"
    old_starts = read_config(starts_path) if starts_path.exists() else {}
    starts = old_starts.copy()
    parts = []
    for sid in series:
        prior = old[old.series == sid] if not old.empty else old
        first = start
        if not prior.empty and start >= old_starts.get(sid, prior.date.min()):
            first = max(start, (date.fromisoformat(prior.date.max()) - timedelta(days=90)).isoformat())
        response = session.get("https://fred.stlouisfed.org/graph/fredgraph.csv", params={"id": sid, "cosd": first}, timeout=25)
        response.raise_for_status()
        frame = pd.read_csv(io.StringIO(response.text))
        frame = frame.rename(columns={frame.columns[0]: "date", sid: "value"})
        frame["value"] = pd.to_numeric(frame.value, errors="coerce")
        frame = frame.loc[frame.date >= first, ["date", "value"]].dropna()
        if not prior.empty:
            recent = prior.sort_values("available_at").drop_duplicates("date", keep="last")
            frame = frame.loc[(frame.value != frame.date.map(recent.set_index("date").value))]
        parts.append(frame.assign(series=sid, available_at=as_of, source="fred"))
        if first == start:
            starts[sid] = min(start, old_starts.get(sid, start))
    count = merge_table(path, pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(),
                        ["series", "date", "available_at"])
    if path.exists():
        save_starts(starts_path, starts, old_starts)
    return count


def sec_rows(data: dict, symbol: str, cik: int, start: str) -> list[dict]:
    rows = []
    for filing, form, accession, document in zip(
        data.get("acceptanceDateTime", []), data.get("form", []),
        data.get("accessionNumber", []), data.get("primaryDocument", []),
    ):
        if form not in SEC_FORMS:
            continue
        accepted = pd.to_datetime(filing, utc=True, errors="coerce")
        if pd.isna(accepted) or accepted.date().isoformat() < start:
            continue
        rows.append({
            "source": "sec", "id": accession, "symbol": symbol, "form": form, "title": form,
            "url": f"https://www.sec.gov/Archives/edgar/data/{cik}/{accession.replace('-', '')}/{quote(document)}",
            "published_at": accepted.isoformat(), "source_seen_at": None,
        })
    return rows


def fetch_sec(symbols: list[str], start: str, ua: str, session: requests.Session) -> list[dict]:
    def get(url: str) -> dict:
        time.sleep(0.15)
        r = session.get(url, headers={"User-Agent": ua}, timeout=20)
        r.raise_for_status()
        return r.json()

    companies = get("https://www.sec.gov/files/company_tickers.json")
    ciks = {normalize_symbol(item["ticker"]): int(item["cik_str"]) for item in companies.values()}
    rows = []
    for sym in symbols:
        if sym not in ciks:
            continue
        cik = ciks[sym]
        base = "https://data.sec.gov/submissions/"
        filings = get(f"{base}CIK{cik:010}.json")["filings"]
        rows.extend(sec_rows(filings["recent"], sym, cik, start))
        for chunk in filings.get("files", []):
            if chunk["filingTo"] >= start:
                rows.extend(sec_rows(get(base + chunk["name"]), sym, cik, start))
    return rows


def gdelt_rows(articles: list[dict]) -> list[dict]:
    rows = []
    for article in articles:
        seen = pd.to_datetime(article.get("seendate"), format="%Y%m%dT%H%M%SZ", utc=True, errors="coerce")
        url = article.get("url")
        if not url or pd.isna(seen):
            continue
        rows.append({
            "source": "gdelt", "id": url, "symbol": "", "form": "", "title": article.get("title", ""),
            "url": url, "published_at": None, "source_seen_at": seen.isoformat(),
        })
    return rows


def fetch_gdelt(query: str, start: str, session: requests.Session) -> list[dict]:
    today = datetime.now(timezone.utc).date()
    requested = date.fromisoformat(start)
    first = max(requested, today - timedelta(days=89))
    if first != requested:
        print(f"[archive] GDELT DOC fetch limited to recent history from {first}")
    rows = []
    while first <= today:
        last = min(today, first + timedelta(days=6))
        params = {
            "query": query, "mode": "artlist", "format": "json", "maxrecords": 250, "sort": "datedesc",
            "startdatetime": first.strftime("%Y%m%d000000"), "enddatetime": last.strftime("%Y%m%d235959"),
        }
        response = session.get("https://api.gdeltproject.org/api/v2/doc/doc", params=params, timeout=30)
        response.raise_for_status()
        articles = response.json().get("articles", [])
        if len(articles) == 250:
            print(f"[archive] GDELT result capped at 250 articles for {first} to {last}")
        rows.extend(gdelt_rows(articles))
        first = last + timedelta(days=1)
        if first <= today:
            time.sleep(5)
    return rows


def rss_rows(body: bytes, start: str) -> list[dict]:
    rows = []
    for item in ElementTree.fromstring(body).findall("./channel/item"):
        url = item.findtext("link")
        try:
            published = parsedate_to_datetime(item.findtext("pubDate") or "")
        except (ValueError, TypeError, OverflowError):
            continue
        if not url or published.tzinfo is None or published.date().isoformat() < start:
            continue
        rows.append({
            "source": "yahoo_rss", "id": url, "symbol": "", "form": "", "title": item.findtext("title") or "",
            "url": url, "published_at": published.astimezone(timezone.utc).isoformat(), "source_seen_at": None,
        })
    return rows


def fetch_rss(symbols: list[str], start: str, session: requests.Session) -> list[dict]:
    # Current RSS only; GDELT supplies broader observed-at history.
    response = session.get("https://feeds.finance.yahoo.com/rss/2.0/headline",
                           params={"s": ",".join(symbols[:20]), "region": "US", "lang": "en-US"}, timeout=20)
    response.raise_for_status()
    return rss_rows(response.content, start)


def refresh_events(root: Path, config: dict, symbols: list[str], start: str, sec_ua: str,
                   session: requests.Session) -> None:
    path = root / "events.parquet"
    old = read_table(path)
    providers = []
    if sec_ua and "@" in sec_ua:
        providers.append(("sec", lambda: fetch_sec(symbols, start, sec_ua, session)))
    else:
        print("[archive] SEC skipped: set SEC_USER_AGENT to name/organization and contact email")
    if config.get("gdelt_query"):
        providers.append(("gdelt", lambda: fetch_gdelt(config["gdelt_query"], start, session)))
    if config.get("rss_news"):
        providers.append(("yahoo_rss", lambda: fetch_rss(symbols, start, session)))
    for name, fetch in providers:
        try:
            rows = pd.DataFrame(fetch())
        except (requests.RequestException, ValueError, ElementTree.ParseError) as exc:
            print(f"[archive] {name} unavailable ({type(exc).__name__}); kept existing rows")
            continue
        if rows.empty:
            continue
        rows = rows.drop_duplicates(["source", "id", "symbol"], keep="last")
        rows["archived_at"] = datetime.now(timezone.utc).isoformat()
        if not old.empty:
            rows = rows.merge(old[["source", "id", "symbol"]], how="left", indicator=True)
            rows = rows.loc[rows.pop("_merge") == "left_only"]
        count = merge_table(path, rows, ["source", "id", "symbol"])
        print(f"[archive] {name}: {count} new events")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--archive", type=Path, default=DEFAULT_ARCHIVE)
    parser.add_argument("--symbols", help="comma-separated symbols, e.g. SPY,AAPL,MSFT")
    parser.add_argument("--start", type=date.fromisoformat, help="override price/macro start")
    parser.add_argument("--event-start", type=date.fromisoformat, help="event backfill start (default: last 7 days)")
    parser.add_argument("--stooq-dir", type=Path, help="local extracted, split-adjusted Stooq CSV/TXT bulk directory")
    parser.add_argument("--paper-ledger", type=Path, default=DEFAULT_PAPER_LEDGER,
                        help="retain price coverage for this ledger's unsettled picks")
    parser.add_argument("--prices-only", action="store_true")
    args = parser.parse_args()
    config = read_config(args.config)
    symbols = sorted(normalize_symbols(args.symbols.split(",") if args.symbols else config["symbols"]))
    if not symbols or any(not re.fullmatch(r"[A-Z0-9^-]{1,15}", s) for s in symbols):
        parser.error("provide a nonempty list of valid symbols")
    start = (args.start or date.fromisoformat(config["start"])).isoformat()
    event_start = (args.event_start or datetime.now(timezone.utc).date() - timedelta(days=6)).isoformat()
    picks = pending_symbols(read_config(args.paper_ledger).get("latest", {})) if args.paper_ledger.exists() else set()
    price_symbols = sorted(set(symbols) | picks)
    print(f"[archive] prices: {refresh_prices(args.archive, price_symbols, start, args.stooq_dir)} rows refreshed")
    if not args.prices_only:
        with requests.Session() as session:
            try:
                count = refresh_macro(args.archive, config.get("macro", []), start, session)
                print(f"[archive] macro: {count} new observations/revisions")
            except requests.RequestException as exc:
                print(f"[archive] FRED unavailable ({type(exc).__name__}); kept existing rows")
            refresh_events(args.archive, config, symbols, event_start, os.getenv("SEC_USER_AGENT", ""), session)


if __name__ == "__main__":
    main()
