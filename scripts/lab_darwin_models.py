"""Timestamp-gated features and execution-aligned Darwin lab models."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path

import exchange_calendars as xcals
import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier, RandomForestClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from lab_archive import normalize_symbols, read_table
from lab_replay import folds, rank_weights, variant_id

FAMILIES = ("logistic", "boosting", "forest", "momentum", "spy_daily", "cash")
FEATURES = ("price", "momentum", "volatility", "macro", "events")


@dataclass(frozen=True)
class Genome:
    family: str
    features: tuple[str, ...] = ()
    lookback: int = 0
    horizon: int = 1
    threshold: float = 0.0
    top: int = 1
    exposure: float = 1.0
    universe: str = "all"

    def __post_init__(self):
        object.__setattr__(self, "features", tuple(sorted(set(self.features))))

    @property
    def id(self) -> str:
        return variant_id(asdict(self))


@dataclass
class Panel:
    opens: pd.DataFrame
    closes: pd.DataFrame
    volume: pd.DataFrame
    macro: np.ndarray
    events: np.ndarray


def timed_features(archive: Path, dates: pd.DatetimeIndex, symbols, calendar) -> tuple[np.ndarray, np.ndarray]:
    limits = pd.DatetimeIndex([calendar.session_close(day) for day in dates])
    macro, events = (np.zeros((len(dates), len(symbols))) for _ in range(2))
    observations = read_table(archive / "macro.parquet")
    if not observations.empty:
        observed = pd.to_datetime(observations.available_at, utc=True, format="ISO8601", errors="coerce")
        for _, rows in observations.assign(seen=observed).dropna(subset=["seen"]).groupby("series"):
            rows = rows.sort_values(["seen", "date"])
            latest = {}
            cursor = 0
            records = list(rows.itertuples())
            for i, limit in enumerate(limits):
                while cursor < len(records) and records[cursor].seen <= limit:
                    row = records[cursor]
                    latest[row.date] = row.value
                    cursor += 1
                dates_seen = sorted(latest)[-2:]
                if len(dates_seen) == 2:
                    a, b = (latest[day] for day in dates_seen)
                    macro[i] += np.tanh((b - a) / max(abs(a), 1e-6))
    articles = read_table(archive / "events.parquet")
    if not articles.empty:
        timestamps = articles.reindex(columns=["archived_at", "published_at", "source_seen_at"]).apply(
            lambda col: pd.to_datetime(col, utc=True, format="ISO8601", errors="coerce"))
        seen = timestamps.max(axis=1).loc[timestamps.archived_at.notna()]
        lookup = {symbol: col for col, symbol in enumerate(symbols)}
        for idx, available in seen.items():
            i = limits.searchsorted(available)
            if i < len(limits) and available > limits[i] - pd.Timedelta(days=7):
                symbol = articles.at[idx, "symbol"]
                if symbol in lookup:
                    events[i, lookup[symbol]] += 1
                elif not symbol:
                    events[i] += 1
    return macro, events


def load_panel(archive: Path, symbols: list[str], end: str, start: str | None = None) -> Panel:
    symbols = sorted(normalize_symbols(symbols))
    filters = [("date", "<", end), ("symbol", "in", symbols)]
    if start:
        filters.append(("date", ">=", start))
    rows = pd.read_parquet(archive / "prices.parquet", filters=filters)
    if rows.empty:
        raise ValueError("No eligible Darwin prices")
    rows.date = pd.to_datetime(rows.date)
    calendar = xcals.get_calendar("XNYS", start=rows.date.min(), end=rows.date.max())
    dates = calendar.sessions_in_range(rows.date.min(), rows.date.max())
    prices = [rows.pivot(index="date", columns="symbol", values=col).reindex(index=dates, columns=symbols)
              for col in ("open", "close", "volume")]
    return Panel(*prices, *timed_features(archive, dates, symbols, calendar))


def inputs(panel: Panel, genome: Genome) -> tuple[np.ndarray, np.ndarray]:
    closes = panel.closes
    daily = closes.pct_change(fill_method=None)
    columns = {
        "price": daily.to_numpy(),
        "momentum": closes.pct_change(max(genome.lookback, 1), fill_method=None).to_numpy(),
        "volatility": daily.rolling(max(genome.lookback, 1)).std().to_numpy(),
        "macro": panel.macro,
        "events": np.log1p(panel.events),
    }
    valid = closes.notna() & (closes > 0)
    if genome.universe == "liquid":
        valid &= (closes * panel.volume).rolling(20).mean() >= 10_000_000
    features = genome.features or ("momentum",)
    return np.stack([columns[key] for key in features], axis=-1), valid.to_numpy()


def fit(panel: Panel, genome: Genome, x: np.ndarray, valid: np.ndarray, train: slice):
    if genome.family not in FAMILIES[:3]:
        return None
    labels = (panel.closes.shift(-genome.horizon) / panel.opens.shift(-1) - 1).to_numpy()
    x_train, y = x[train], labels[train]
    mask = valid[train] & np.isfinite(x_train).all(axis=-1) & np.isfinite(y)
    if np.unique(y[mask] > 0).size < 2:
        return None
    machines = {
        "logistic": lambda: make_pipeline(StandardScaler(), LogisticRegression(max_iter=150, random_state=0)),
        "boosting": lambda: HistGradientBoostingClassifier(max_iter=40, max_leaf_nodes=7, random_state=0),
        "forest": lambda: RandomForestClassifier(n_estimators=24, max_depth=4, min_samples_leaf=20,
                                                  random_state=0, n_jobs=1),
    }
    return machines[genome.family]().fit(x_train[mask], y[mask] > 0)


def positions(genome: Genome, x: np.ndarray, valid: np.ndarray, symbols, model) -> np.ndarray:
    scores = np.full(valid.shape, -np.inf)
    mask = valid & np.isfinite(x).all(axis=-1)
    if genome.family == "spy_daily":
        scores[valid & (np.asarray(symbols) == "SPY")] = 1
    elif genome.family == "momentum":
        scores[mask] = x[mask, 0]
    elif model is not None and mask.any():
        scores[mask] = model.predict_proba(x[mask])[:, 1]
    return rank_weights(scores, genome.top, genome.threshold) * genome.exposure


def simulate(panel: Panel, genome: Genome, config: dict, not_before: int = 0) -> pd.DataFrame:
    x, valid = inputs(panel, genome)
    purge = max(genome.horizon, config["purge_sessions"])
    windows = folds(len(x), config["train_sessions"], config["test_sessions"], purge,
                    config["embargo_sessions"], not_before, exit_lag=0)
    if not windows:
        raise ValueError("Not enough sessions for Darwin walk-forward")
    realized = (panel.closes / panel.opens - 1).to_numpy()
    cost = (config["commission_bps"] + config["slippage_bps"]) / 10000
    book = []
    for train, test in windows:
        if not_before:
            train = slice(max(0, not_before - purge - config["train_sessions"]), not_before - purge)
        model = fit(panel, genome, x, valid, train)
        for i in range(test.start, test.stop):
            weights = positions(genome, x[i - 1], valid[i - 1], panel.closes.columns, model)
            r = realized[i]
            if not np.isfinite(r[weights > 0]).all():
                raise ValueError("Missing execution marks for a Darwin position")
            net = np.dot(weights, (1 + np.nan_to_num(r)) * (1 - cost) ** 2 - 1)
            book.append((panel.closes.index[i], float(net), 2 * weights.sum()))
    return pd.DataFrame(book, columns=["date", "return", "turnover"]).set_index("date")
