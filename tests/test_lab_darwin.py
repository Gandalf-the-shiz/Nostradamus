from dataclasses import asdict
import json

import exchange_calendars as xcals
import numpy as np
import pandas as pd
import pytest

from lab_archive import DEFAULT_CONFIG, read_config
from lab_daily import run as daily
from lab_darwin import evolve, forward_rows, normalize_genome, rank_trials, run, settings, summarize_book, vault_available
from lab_darwin_models import Genome, load_panel, simulate
from lab_replay import history


def config():
    return dict(read_config(DEFAULT_CONFIG), symbols=["MSFT", "SPY", "AAPL"], train_sessions=65, test_sessions=25,
                min_dsr=0.0, darwin={"population": 8, "elites": 2, "immigrants": 1, "forward_slots": 2,
                                     "forward_sessions": 3})


def write_prices(tmp_path, end="2025-04-30"):
    calendar = xcals.get_calendar("XNYS", start="2021-01-04", end=end)
    dates = calendar.sessions
    days = np.arange(len(dates))
    rows = []
    for i, sym in enumerate(config()["symbols"]):
        price = 100 + days / 15 + np.sin(days / (4 + i))
        net = 0.007 * np.sin(days / (3 + i)) + 0.0008
        rows.append(pd.DataFrame({
            "date": dates.strftime("%Y-%m-%d"), "symbol": sym, "open": price, "close": price * (1 + net),
            "high": price + 3, "low": price - 3, "volume": 1_000_000, "source": "fixture",
            "observed_at": [str(calendar.session_close(day) + pd.Timedelta(minutes=1)) for day in dates],
        }))
    pd.concat(rows, ignore_index=True).to_parquet(tmp_path / "prices.parquet")


def test_genomes_dedupe_and_evolve_deterministically():
    a = Genome("logistic", ["price", "events", "price"])
    b = Genome("logistic", ("events", "price"))
    assert a.id == b.id and len({a, b}) == 1
    cfg = settings(config())
    features = ("price", "momentum", "volatility")
    _, initial = evolve([], set(), cfg, 0, features)
    ranked = [row for row in initial if row["genome"]["family"] in ("logistic", "forest", "boosting")]
    seen = {row["id"] for row in initial}
    result = evolve(ranked, seen, cfg, 1, features)
    assert result == evolve(ranked, seen, cfg, 1, features)
    elites, children = result
    assert elites == [r["id"] for r in ranked[:2]]
    assert len({r["id"] for r in children} - seen) == len(children)
    assert len(elites) + len(children) == cfg["population"]
    assert any(len(r["parents"]) == 2 for r in children)


def test_cumulative_trials_lower_dsr():
    rng = np.random.default_rng(9)
    book = pd.DataFrame({"return": rng.normal(.001, .01, 120), "turnover": 1})
    genome = Genome("momentum", ("momentum",), 10)
    row = {"id": genome.id, "genome": asdict(genome), "metrics": summarize_book(book)}
    early = rank_trials([row], 4, settings(config()), [row])[0]
    late = rank_trials([row], 64, settings(config()), [row])[0]
    assert late["trials"] == 64
    assert late["metrics"]["dsr"] < early["metrics"]["dsr"]


@pytest.mark.parametrize("family, features", [
    ("logistic", ("volatility",)), ("logistic", ("volatility", "price")), ("momentum", ("price",)),
])
def test_crossover_repairs_missing_lookback_before_hashing(family, features):
    inherited = asdict(Genome(family, features, lookback=0))
    child = normalize_genome(inherited)
    assert child.lookback >= 2
    assert child.id == normalize_genome(inherited | {"lookback": child.lookback}).id


def test_delayed_macro_and_events_and_future_prices_do_not_leak(tmp_path):
    write_prices(tmp_path)
    origin = pd.Timestamp("2022-08-08")
    end = (origin + pd.Timedelta(days=3)).date().isoformat()
    after_close = "2022-08-08T20:01:00Z"
    pd.DataFrame([{"date": "2022-08-01", "series": "VIX", "value": 8, "available_at": "2022-08-02T18:00:00Z"},
                  {"date": "2022-08-02", "series": "VIX", "value": 10, "available_at": after_close}]
                 ).to_parquet(tmp_path / "macro.parquet")
    pd.DataFrame([{"symbol": "SPY", "archived_at": after_close, "published_at": "2022-08-08T18:00:00Z"}]
                 ).to_parquet(tmp_path / "events.parquet")
    cfg = settings(config())
    panel = load_panel(tmp_path, cfg["symbols"], end)
    i, j = panel.closes.index.get_loc(origin), panel.closes.columns.get_loc("SPY")
    assert panel.events[i, j] == panel.macro[i, j] == 0
    assert panel.events[i + 1, j] == 1 and panel.macro[i + 1, j] > 0
    genome = Genome("logistic", ("price", "events", "macro"), horizon=5, threshold=.50)
    before = simulate(panel, genome, cfg)
    prices = pd.read_parquet(tmp_path / "prices.parquet")
    prices.loc[prices.date > origin.date().isoformat(), "close"] *= 10
    prices.to_parquet(tmp_path / "prices.parquet")
    after = simulate(load_panel(tmp_path, cfg["symbols"], end), genome, cfg)
    pd.testing.assert_frame_equal(before.loc[:origin], after.loc[:origin])


def test_forward_slots_retire_loser_and_reserve_one_vault(tmp_path, monkeypatch):
    write_prices(tmp_path)
    cfg = config()
    path, summary, journal = (tmp_path / name for name in ("paper.json", "darwin.json", "journal"))
    now = pd.Timestamp("2025-01-04T22:00Z")
    book = pd.DataFrame({"return": np.tile([.009, .014, -.001], 30), "turnover": 1})
    monkeypatch.setattr("lab_darwin.simulate", lambda *args: book)
    first = run(tmp_path, journal, path, summary, cfg, now)
    winner, loser = first["active"]
    assert first["trials"] == 8
    assert forward_rows({"mode": "offline_smoke"}, winner, "2025-01-04") == []
    paper = {"mode": "paper", "orders_enabled": False, "ledger": [
        {"signal_session": f"2025-01-{day:02}", "execution_session": f"2025-01-{day + 1:02}",
         "agents": {f"darwin:{winner}": {"net_return": ret, "turnover": 1},
                    f"darwin:{loser}": {"net_return": -ret, "turnover": 1}}}
        for day, ret in zip((6, 7, 8), (.01, .02, -.001))]}
    path.write_text(json.dumps(paper))
    checkpoints = []
    second = run(tmp_path, journal, path, summary, cfg, pd.Timestamp("2025-01-11T22:00Z"),
                 checkpoint=lambda p: checkpoints.append(history(p)[-1]))
    assert second["trials"] == 15
    assert [(row["type"], row["mode"]) for row in checkpoints] == [("reserve", "research"), ("reserve", "vault")]
    attempt = checkpoints[-1:]
    assert attempt[0]["id"] == winner
    assert second["vault"][winner]["passed"]
    assert loser not in second["active"]
    retired = {row["id"]: row["reason"] for row in history(journal / "darwin" / "graveyard.jsonl")}
    assert "forward" in retired[loser]
    assert not vault_available(attempt, winner, pd.Timestamp("2025-02-01"), 1)
    assert not vault_available(attempt, loser, pd.Timestamp("2025-01-12"), 1)
    assert vault_available(attempt, loser, pd.Timestamp("2025-02-01"), 1)


def test_daily_darwin_weighted_book_settles_without_changing_legacy(tmp_path, monkeypatch):
    write_prices(tmp_path)
    cfg = config()
    out = tmp_path / "live"
    genome = Genome("momentum", ("momentum",), lookback=5, threshold=-1.0, top=2, exposure=.5)
    roster = {"mode": "paper", "orders_enabled": False, "settings": settings(cfg),
              "window": {"start": "2022-12-01", "end": "2024-12-01"},
              "active": {genome.id: {"genome": asdict(genome), "promoted": "2025-04-28"}}}
    monkeypatch.setattr("lab_daily.make_forecasts", lambda rows, day: ([], {"spy": ["SPY"]}))
    first = daily(tmp_path, out, cfg, pd.Timestamp("2025-04-29T22:00Z"), darwin=roster)
    second = daily(tmp_path, out, cfg, pd.Timestamp("2025-04-30T22:00Z"), darwin=roster)
    key = f"darwin:{genome.id}"
    picks = first["latest"]["weights"][key]
    assert len(picks) == 2 and sum(picks.values()) == .5
    agents = second["ledger"][0]["agents"]
    earned = sum(agents[key]["symbol_returns"][symbol] * weight for symbol, weight in picks.items())
    assert agents[key]["equity"] == pytest.approx(20 * (1 + earned))
    assert agents[key]["turnover"] == 1 and "turnover" not in agents["spy"]
    assert second["orders_enabled"] is False


@pytest.mark.parametrize("change", [{"symbols": ["SPY"]}, {"commission_bps": 3}])
def test_daily_skips_mismatched_darwin_roster_without_blocking_legacy(tmp_path, monkeypatch, capsys, change):
    write_prices(tmp_path)
    cfg = config()
    out = tmp_path / "live"
    genome = Genome("spy_daily")
    key = f"darwin:{genome.id}"
    roster = {"mode": "paper", "orders_enabled": False, "settings": settings(cfg),
              "window": {"start": "2022-12-01", "end": "2024-12-01"},
              "active": {genome.id: {"genome": asdict(genome), "promoted": "2025-04-28"}}}
    monkeypatch.setattr("lab_daily.make_forecasts", lambda rows, day: ([], {"spy": ["SPY"]}))
    first = daily(tmp_path, out, cfg, pd.Timestamp("2025-04-29T22:00Z"), darwin=roster)
    assert first["latest"]["picks"][key] == ["SPY"]
    second = daily(tmp_path, out, cfg | change, pd.Timestamp("2025-04-30T22:00Z"), darwin=roster)
    assert second["latest"]["picks"] == {"spy": ["SPY"]}
    assert set(second["ledger"][0]["agents"]) == {"spy", key}
    assert "skipping Darwin books" in capsys.readouterr().out
