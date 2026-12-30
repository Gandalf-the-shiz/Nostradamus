"""Costed, purged walk-forward replay with a one-shot holdout vault."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
from itertools import product
import json
import math
import os
from pathlib import Path
from statistics import NormalDist

import exchange_calendars as xcals
import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from lab_archive import DEFAULT_ARCHIVE, DEFAULT_CONFIG, ROOT, normalize_symbol, normalize_symbols, read_config

DEFAULT_JOURNAL = ROOT / "journal"
NORMAL = NormalDist()


def timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def variant_id(variant: dict) -> str:
    return hashlib.sha256(json.dumps(variant, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]


def expand_variants(specs: list[dict]) -> dict[str, dict]:
    variants = {}
    for spec in specs:
        for values in product(*(v if isinstance(v, list) else [v] for v in spec.values())):
            raw = dict(zip(spec, values))
            strategy = raw.pop("strategy")
            if strategy in ("momentum", "direction"):
                variant = {"strategy": strategy, "lookback": int(raw.pop("lookback", 20)), "top": int(raw.pop("top", 2))}
                if variant["lookback"] < 2 or variant["top"] < 1:
                    raise ValueError("lookback must be >= 2 and top must be >= 1")
            elif strategy == "buy_hold":
                variant = {"strategy": strategy, "symbol": normalize_symbol(raw.pop("symbol", "SPY"))}
            elif strategy == "cash":
                variant = {"strategy": strategy}
            else:
                raise ValueError(f"Unknown strategy: {strategy}")
            if raw:
                raise ValueError(f"Unexpected parameters for {strategy}: {sorted(raw)}")
            variants[variant_id(variant)] = variant
    return variants


def append_event(path: Path, row: dict) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, sort_keys=True, allow_nan=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def history(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


@contextmanager
def journal_lock(journal: Path):
    journal.mkdir(parents=True, exist_ok=True)
    lock = journal / ".replay.lock"
    try:
        with lock.open("x", encoding="utf-8") as handle:
            handle.write(str(os.getpid()))
    except FileExistsError as exc:
        raise ValueError(f"Journal is locked: {lock}") from exc
    try:
        yield
    finally:
        lock.unlink()


def vault_window(journal: Path, now: pd.Timestamp | None = None) -> dict:
    path = journal / "vault.json"
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    end = (now if now is not None else pd.Timestamp.now(tz="UTC")).strftime("%Y-%m-%d")
    start = (pd.Timestamp(end) - pd.DateOffset(years=2)).strftime("%Y-%m-%d")
    with path.open("x", encoding="utf-8") as handle:
        json.dump({"start": start, "end": end}, handle)
    return {"start": start, "end": end}


def reserve_vault(journal: Path, ident: str, window: dict, context: dict) -> None:
    path = journal / "vault-attempts.jsonl"
    if any(row["id"] == ident for row in history(path)):
        raise ValueError(f"Vault already used for variant {ident}")
    if not any(row["id"] == ident and row["mode"] == "research" and row["context"] == context and "metrics" in row
               for row in history(journal / "results.jsonl")):
        raise ValueError(f"Variant {ident} must have a completed research run with the same context before vault access")
    append_event(path, {"at": timestamp(), "id": ident, "window": window, "context": context})


def load_panels(path: Path, symbols: list[str], end_exclusive: str) -> tuple[pd.DataFrame, pd.DataFrame]:
    rows = pd.read_parquet(path, columns=["date", "symbol", "open", "close"],
                           filters=[("date", "<", end_exclusive), ("symbol", "in", list(set(symbols)))])
    if rows.empty:
        raise ValueError("No eligible price rows. Run lab_archive.py with more history.")
    rows["date"] = pd.to_datetime(rows.date)
    calendar = xcals.get_calendar("XNYS", start=rows.date.min(), end=rows.date.max())
    dates = calendar.sessions_in_range(rows.date.min(), rows.date.max())
    return tuple(rows.pivot(index="date", columns="symbol", values=key).reindex(dates) for key in ("open", "close"))


def folds(n_dates: int, train: int, test: int, purge: int, embargo: int,
          not_before: int = 0, *, exit_lag: int = 1) -> list[tuple[slice, slice]]:
    if min(train, test, purge) < 1 or embargo < 0:
        raise ValueError("train, test, and purge must be positive; embargo cannot be negative")
    windows = []
    end = n_dates - exit_lag
    for start in range(max(train + purge + 1, not_before), end, test + embargo):
        train_end = start - purge
        stop = min(start + test, end)
        windows.append((slice(train_end - train, train_end), slice(start, stop)))
    return windows


def direction_features(close: pd.DataFrame, lookback: int) -> np.ndarray:
    # Indexed by the execution open; rows contain only the preceding session's close information.
    features = [close.pct_change(lag, fill_method=None).shift(1).to_numpy() for lag in (1, 5, lookback)]
    vol = close.pct_change(fill_method=None).rolling(lookback).std().shift(1).to_numpy()
    return np.stack([*features, vol], axis=-1)


def rank_weights(scores: np.ndarray, top: int, minimum: float = -math.inf) -> np.ndarray:
    valid = np.flatnonzero(np.isfinite(scores) & (scores > minimum))
    ranked = valid[np.argsort(-scores[valid], kind="stable")[:top]]
    target = np.zeros(scores.shape)
    if len(ranked):
        target[ranked] = 1 / len(ranked)
    return target


def replay(opens: pd.DataFrame, closes: pd.DataFrame, variant: dict,
           windows: list[tuple[slice, slice]], cost_bps: float) -> pd.DataFrame:
    if not windows:
        raise ValueError("Not enough archive sessions for the configured train/test split")
    if not 0 <= cost_bps < 10000:
        raise ValueError("Total per-side cost must be within [0, 10000) bps")
    opening = opens.to_numpy(dtype=float)
    closing = closes.to_numpy(dtype=float)
    with np.errstate(invalid="ignore", divide="ignore"):
        realized = np.vstack((opening[1:] / opening[:-1] - 1, np.full(opens.shape[1], np.nan)))
    strategy = variant["strategy"]
    momentum = features = None
    if strategy == "momentum":
        momentum = closes.pct_change(variant["lookback"], fill_method=None).shift(1).to_numpy()
    if strategy == "direction":
        features = direction_features(closes, variant["lookback"])
    benchmark = None
    if strategy == "buy_hold":
        if variant["symbol"] not in opens:
            raise ValueError(f"Missing benchmark: {variant['symbol']}")
        benchmark = opens.columns.get_loc(variant["symbol"])

    rows = []
    for train, test in windows:
        model = None
        if features is not None:
            x, y = features[train], realized[train]
            valid = np.isfinite(x).all(axis=-1) & np.isfinite(y)
            labels = y[valid] > 0
            if len(np.unique(labels)) == 2:
                model = make_pipeline(StandardScaler(), LogisticRegression(random_state=0))
                model.fit(x[valid], labels)
        prev = np.zeros(opens.shape[1])
        for i in range(test.start, test.stop):
            target = np.zeros_like(prev)
            if benchmark is not None:
                if prev[benchmark] or np.isfinite(closing[i - 1, benchmark]):
                    target[benchmark] = 1
            elif momentum is not None:
                target = rank_weights(momentum[i], variant["top"])
            elif model is not None:
                x = features[i]
                valid = np.isfinite(x).all(axis=-1)
                scores = np.full(len(prev), np.nan)
                if valid.any():
                    scores[valid] = model.predict_proba(x[valid])[:, 1]
                target = rank_weights(scores, variant["top"], minimum=0.5)
            available = np.isfinite(opening[i]) & (opening[i] > 0)
            target[~available] = 0  # Unfilled entry stays in cash; no hindsight redistribution.
            held = target > 0
            if not np.isfinite(realized[i, held]).all():
                missing = list(opens.columns[held & ~np.isfinite(realized[i])])
                raise ValueError(f"Missing exit marks on {opens.index[i + 1].date()} for {missing}")
            turnover = float(np.abs(target - prev).sum())
            contribution = target[held] * realized[i, held]
            gross = 1 + contribution.sum()
            net = gross * (1 - turnover * cost_bps / 10000) - 1
            prev = np.zeros_like(target)
            prev[held] = (target[held] + contribution) / gross
            if i == test.stop - 1:
                # Flat through embargo; charge one liquidation at the next open.
                exit_turnover = float(prev.sum())
                net = (1 + net) * (1 - exit_turnover * cost_bps / 10000) - 1
                turnover += exit_turnover
            rows.append({"date": opens.index[i], "return": net, "turnover": turnover})
    book = pd.DataFrame(rows).set_index("date")
    return book.reindex(opens.index[opens.index.get_loc(book.index[0]):opens.index.get_loc(book.index[-1]) + 1],
                        fill_value=0)


def return_stats(net_returns: np.ndarray) -> tuple[float, float, float]:
    returns = np.asarray(net_returns, dtype=float)
    if len(returns) < 3 or not np.isfinite(returns).all():
        return 0.0, 0.0, 3.0
    mean, sd = float(returns.mean()), float(returns.std(ddof=1))
    if sd <= 1e-15:
        return 0.0, 0.0, 3.0
    centered = (returns - mean) / float(returns.std())
    return mean / sd, float(np.mean(centered ** 3)), float(np.mean(centered ** 4))


def deflated_sharpe(net_returns: np.ndarray, trials: int, sharpe_dispersion: float = 0.0) -> float | None:
    """Probability that daily Sharpe exceeds the selection-adjusted null benchmark."""
    n = len(net_returns)
    if n < 3 or np.std(net_returns) <= 1e-15:
        return None
    sr, skew, kurtosis = return_stats(net_returns)
    return deflated_sharpe_stats(n, sr, skew, kurtosis, trials, sharpe_dispersion)


def deflated_sharpe_stats(n: int, sr: float, skew: float, kurtosis: float,
                          trials: int, sharpe_dispersion: float = 0.0) -> float | None:
    expected_max = 0.0
    if trials > 1:
        euler = 0.5772156649015329
        sigma = max(sharpe_dispersion, 1 / math.sqrt(n - 1))
        expected_max = sigma * ((1 - euler) * NORMAL.inv_cdf(1 - 1 / trials)
                                + euler * NORMAL.inv_cdf(1 - 1 / (trials * math.e)))
    denominator = 1 - skew * sr + (kurtosis - 1) * sr ** 2 / 4
    if denominator <= 0:
        return None
    return NORMAL.cdf((sr - expected_max) * math.sqrt(n - 1) / math.sqrt(denominator))


def metrics(book: pd.DataFrame, trials: int, dispersion: float) -> dict:
    r = book["return"].to_numpy()
    equity = np.r_[1, np.cumprod(1 + r)]
    active = r[r != 0]
    return {
        "n": len(r), "net_return": float(equity[-1] - 1), "sharpe": return_stats(r)[0] * math.sqrt(252),
        "max_drawdown": float(np.min(equity / np.maximum.accumulate(equity) - 1)),
        "avg_daily_turnover": float(book.turnover.mean()),
        "hit_rate": float(np.mean(active > 0)) if len(active) else None,
        "dsr": deflated_sharpe(r, trials, dispersion),
    }


def run(archive: Path, journal: Path, config: dict, vault: str | None = None) -> list[dict]:
    variants = expand_variants(config["variants"])
    if not variants:
        raise ValueError("Configure at least one strategy variant")
    if vault and vault not in variants:
        raise ValueError(f"Unknown vault variant {vault}; keep the preregistered variant in config")
    context = {key: config[key] for key in ("symbols", "train_sessions", "test_sessions", "purge_sessions",
                                             "embargo_sessions", "commission_bps", "slippage_bps",
                                             "min_net_sharpe", "min_dsr")}
    context["symbols"] = normalize_symbols(context["symbols"])
    commission, slippage = context["commission_bps"], context["slippage_bps"]
    if min(commission, slippage) < 0:
        raise ValueError("Commission and slippage must be non-negative")
    with journal_lock(journal):
        window = vault_window(journal)
        path = journal / "results.jsonl"
        prior = history(path)
        if vault:
            reserve_vault(journal, vault, window, context)
        end = (pd.Timestamp(window["end"]) + pd.Timedelta(days=1)).strftime("%Y-%m-%d") if vault else window["start"]
        opens, closes = load_panels(archive / "prices.parquet", context["symbols"], end)
        not_before = int(opens.index.searchsorted(pd.Timestamp(window["start"]))) if vault else 0
        if vault and (pd.Timestamp(window["end"]) - opens.index[-1]).days > 7:
            raise ValueError("Vault price data is stale relative to the frozen end; attempt was consumed")
        windows = folds(len(opens), context["train_sessions"], context["test_sessions"],
                        context["purge_sessions"], context["embargo_sessions"], not_before)
        selected = {vault: variants[vault]} if vault else variants
        trials = len([r for r in prior if r["mode"] == "research" and r["variant"]["strategy"] != "cash"])
        if not vault:
            trials += sum(v["strategy"] != "cash" for v in selected.values())
        trials = max(1, trials)
        books, failures = {}, {}
        for ident, variant in selected.items():
            try:
                books[ident] = replay(opens, closes, variant, windows, commission + slippage)
            except ValueError as exc:
                failures[ident] = str(exc)
        srs = [r["metrics"]["sharpe"] / math.sqrt(252) for r in prior
               if r["mode"] == "research" and r["variant"]["strategy"] != "cash" and "metrics" in r]
        if not vault:
            srs.extend(return_stats(b["return"].to_numpy())[0] for i, b in books.items()
                       if variants[i]["strategy"] != "cash")
        dispersion = float(np.std(srs, ddof=1)) if len(srs) > 1 else 0.0
        results = []
        for ident, variant in selected.items():
            row = {"at": timestamp(), "id": ident, "variant": variant, "mode": "vault" if vault else "research",
                   "trials": trials, "window": window, "context": context}
            if ident in books:
                book = books[ident]
                row["metrics"] = metrics(book, trials, dispersion)
                row["first"] = book.index[0].date().isoformat()
                row["last"] = book.index[-1].date().isoformat()
                row["folds"] = len(windows)
                passed = row["metrics"]["sharpe"] > config["min_net_sharpe"] and (
                    row["metrics"]["dsr"] or 0
                ) >= config["min_dsr"]
                row["decision"] = "baseline" if variant["strategy"] == "cash" else ("pass" if passed else "fail")
            else:
                row.update(decision="fail", error=failures[ident])
            append_event(path, row)
            if row["decision"] == "fail":
                append_event(journal / "graveyard.jsonl", row)
            results.append(row)
        return results


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, default=DEFAULT_ARCHIVE)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--journal", type=Path, default=DEFAULT_JOURNAL)
    parser.add_argument("--vault", metavar="VARIANT_ID", help="consume this variant's one holdout attempt")
    args = parser.parse_args()
    try:
        rows = run(args.archive, args.journal, read_config(args.config), args.vault)
    except (ValueError, FileNotFoundError) as exc:
        parser.error(str(exc))
    for row in rows:
        print(json.dumps({key: row[key] for key in row if key in ("id", "variant", "decision", "metrics", "error")},
                         sort_keys=True))
    if not any("metrics" in row for row in rows):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
