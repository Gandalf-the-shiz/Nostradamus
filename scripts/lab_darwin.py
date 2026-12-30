"""Run the deterministic model tournament and publish its paper roster."""
from __future__ import annotations

import argparse
from dataclasses import asdict
import json
import math
from pathlib import Path
import random
import subprocess

import numpy as np
import pandas as pd

from lab_archive import DEFAULT_ARCHIVE, DEFAULT_CONFIG, DEFAULT_PAPER_LEDGER, ROOT, normalize_symbols, read_config
from lab_darwin_models import FAMILIES, Genome, load_panel, simulate
from lab_replay import append_event, deflated_sharpe_stats, history, journal_lock, metrics, return_stats, vault_window

DEFAULT_JOURNAL = ROOT / "journal"
DEFAULT_SUMMARY = DEFAULT_PAPER_LEDGER.with_name("darwin.json")


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def settings(config: dict) -> dict:
    out = {key: config[key] for key in ("symbols", "train_sessions", "test_sessions", "purge_sessions",
                                        "embargo_sessions", "commission_bps", "slippage_bps", "min_dsr",
                                        "min_net_sharpe")}
    out["symbols"] = sorted(normalize_symbols(out["symbols"]))
    out.update({
        "seed": 1729, "population": 24, "elites": 4, "immigrants": 3, "forward_slots": 3,
        "forward_sessions": 40, "forward_min_sharpe": 0.5, "forward_max_drawdown": 0.15,
        "vault_monthly_cap": 1, "turnover_penalty": 0.025, "drawdown_penalty": 0.25,
        "complexity_penalty": 0.015,
    })
    supplied = config.get("darwin", {})
    out.update({key: supplied[key] for key in supplied if key in out and key not in config})
    if not (1 <= out["population"] <= 32 and 1 <= out["elites"] < out["population"]
            and 1 <= out["immigrants"] < out["population"]
            and 1 <= out["forward_slots"] <= out["population"] and out["forward_sessions"] >= 3
            and out["vault_monthly_cap"] >= 0 and min(out["commission_bps"], out["slippage_bps"]) >= 0
            and out["commission_bps"] + out["slippage_bps"] < 10000):
        raise ValueError("Invalid Darwin settings")
    return out


def genes(features: tuple[str, ...]) -> dict:
    return dict(family=FAMILIES[:-2], features=tuple((key,) for key in features) + (features[:3], features),
                lookback=(5, 10, 20, 40, 60), horizon=(1, 3, 5),
                threshold=(0.5, 0.53, 0.56), top=(1, 2, 4), exposure=(0.5, 1.0), universe=("all", "liquid"))


def normalize_genome(values: dict) -> Genome:
    family = values["family"]
    if family == "cash":
        return Genome(family)
    if family == "spy_daily":
        return Genome(family)
    if family == "momentum":
        values = dict(values, features=("momentum",), horizon=1, threshold=0.0)
    elif not values["features"]:
        values = dict(values, features=("price",))
    if set(values["features"]).intersection({"momentum", "volatility"}):
        if values["lookback"] < 2:
            values = dict(values, lookback=20)
    else:
        values = dict(values, lookback=0)
    return Genome(**values)


def evolve(ranked: list[dict], seen: set[str], cfg: dict, generation: int,
           features: tuple[str, ...], reserved: int = 0) -> tuple[list[str], list[dict]]:
    rng = random.Random(cfg["seed"] + generation)
    space = genes(features)
    elites = [row["id"] for row in ranked[:cfg["elites"]]]
    order = {row["id"]: i for i, row in enumerate(ranked)}
    children, known = [], set(seen)
    target = cfg["population"] - len(elites) - reserved

    def add(genome: Genome, parents=(), origin="immigrant"):
        if genome.id not in known and len(children) < target:
            known.add(genome.id)
            children.append({"id": genome.id, "genome": asdict(genome), "parents": list(parents), "origin": origin})

    if not generation:
        for name in ("cash", "spy_daily", "momentum", *FAMILIES[:3]):
            entry = Genome(name) if name in ("cash", "spy_daily") else normalize_genome(
                dict(family=name, features=features[:3], lookback=20, horizon=1,
                     threshold=0.5, top=2, exposure=1.0, universe="all"))
            add(entry, origin="baseline" if name in FAMILIES[3:] else "founder")
    immigrant_start = len(children)
    for _ in range(100 * cfg["immigrants"]):
        if len(children) >= min(target, immigrant_start + cfg["immigrants"]):
            break
        add(normalize_genome({key: rng.choice(choices) for key, choices in space.items()}))
    for _ in range(target * 100):
        if len(children) >= target:
            break
        if not ranked:
            add(normalize_genome({key: rng.choice(choices) for key, choices in space.items()}))
            continue
        parents = [min(rng.sample(ranked, min(3, len(ranked))), key=lambda row: order[row["id"]]) for _ in range(2)]
        values = {key: rng.choice(parents)["genome"][key] for key in space}
        key = rng.choice(tuple(space))
        values[key] = rng.choice(space[key])
        if values["family"] not in space["family"]:
            values["family"] = rng.choice(space["family"])
        add(normalize_genome(values), [parent["id"] for parent in parents], "crossover")
    return elites, children


def summarize_book(book: pd.DataFrame) -> dict:
    result = metrics(book, 1, 0)
    r = book["return"].to_numpy()
    result["moments"] = list(return_stats(r)) if len(r) >= 3 and np.std(r) > 1e-15 else None
    return result


def rank_trials(rows: list[dict], trials: int, cfg: dict, all_results: list[dict]) -> list[dict]:
    sharpes = [row["metrics"]["moments"][0] for row in all_results if row.get("metrics", {}).get("moments")]
    dispersion = float(np.std(sharpes, ddof=1)) if len(sharpes) > 1 else 0.0
    ranked = []
    for row in rows:
        if "metrics" not in row:
            continue
        stats = dict(row["metrics"])
        stats["dsr"] = (deflated_sharpe_stats(stats["n"], *stats["moments"], trials, dispersion)
                        if stats["moments"] else None)
        genome = Genome(**row["genome"])
        complexity = len(genome.features) + (0 if genome.family in FAMILIES[3:] else
                                             1 if genome.family == "logistic" else 2)
        fitness = ((stats["dsr"] or 0) - cfg["turnover_penalty"] * stats["avg_daily_turnover"]
                   + cfg["drawdown_penalty"] * stats["max_drawdown"] - cfg["complexity_penalty"] * complexity)
        ranked.append(dict(row, metrics=stats, trials=trials, fitness=fitness))
    return sorted(ranked, key=lambda row: (-row["fitness"], row["id"]))


def vault_available(attempts: list[dict], ident: str, now: pd.Timestamp, cap: int) -> bool:
    month = now.strftime("%Y-%m")
    return not any(row["id"] == ident for row in attempts) and (
        sum(row["at"].startswith(month) for row in attempts) < cap)


def eligible(row: dict, cfg: dict) -> bool:
    stats = row["metrics"]
    return stats["sharpe"] > cfg["min_net_sharpe"] and (stats["dsr"] or 0) >= cfg["min_dsr"]


def forward_rows(paper: dict, ident: str, promoted: str) -> list[tuple[float, float]]:
    if paper.get("mode") != "paper" or paper.get("orders_enabled") is not False:
        return []
    rows = {}
    for row in paper["ledger"]:
        book = row["agents"].get(f"darwin:{ident}")
        if row["signal_session"] > promoted and book is not None:
            rows[row["execution_session"]] = (book["net_return"], book["turnover"])
    return [rows[day] for day in sorted(rows)]


def forward_failure(stats: dict, cfg: dict) -> str | None:
    if stats["net_return"] <= 0 or stats["sharpe"] < cfg["forward_min_sharpe"]:
        return "forward return or Sharpe below threshold"
    if stats["max_drawdown"] < -cfg["forward_max_drawdown"]:
        return "forward drawdown exceeded limit"
    return None


def run(archive: Path, journal: Path, paper_path: Path, summary_path: Path, config: dict,
        now: pd.Timestamp, *, research_only: bool = False, checkpoint=None) -> dict:
    cfg = settings(config)
    root = journal / "darwin"
    dated = now.date().isoformat()
    at = now.isoformat()
    paper = read_config(paper_path) if paper_path.exists() and not research_only else {}
    with journal_lock(journal):
        root.mkdir(parents=True, exist_ok=True)
        window = vault_window(journal, now)
        settings_path = root / "protocol.json"
        protocol = {"version": 1, "settings": cfg, "window": window, "research_only": research_only}
        if settings_path.exists() and read_config(settings_path) != protocol:
            raise ValueError("Darwin protocol changed; keep the journal and preregister a separate experiment")
        if not settings_path.exists():
            write_json(settings_path, protocol)
        lines = lambda name: root / f"{name}.jsonl"
        generations = history(lines("generations"))
        of = len(generations)
        ledger = history(lines("trials"))
        results = [row for row in ledger if row["type"] == "result"]
        lookup = {row["id"]: row for row in results if row["mode"] == "research"}
        research_results = list(lookup.values())
        graveyard = {row["id"] for row in history(lines("graveyard"))}
        attempts = [row for row in ledger if row["type"] == "reserve" and row["mode"] == "vault"]
        trials = sum(row["type"] == "reserve" for row in ledger)
        prev = generations[-1] if generations else {}
        active = dict(prev.get("active", {}))
        vault_outcomes = dict(prev.get("vault", {}))
        panel = load_panel(archive, cfg["symbols"], window["start"])
        market_features = ("price", "momentum", "volatility")
        features = market_features + tuple(key for key, values in (("macro", panel.macro), ("events", panel.events))
                                           if np.any(values))

        def retire(ident: str, reason: str) -> None:
            if ident not in graveyard:
                append_event(lines("graveyard"), {"id": ident, "at": at, "generation": of, "reason": reason})
                graveyard.add(ident)

        seen = {row["id"] for row in ledger} | graveyard
        parents = rank_trials([lookup[ident] for ident in prev.get("population", []) if ident in lookup
                               and ident not in graveyard], trials, cfg, research_results)
        reserved = sum(row["type"] == "reserve" and row["mode"] == "research" and row["generation"] == of
                       for row in ledger)
        elites, candidates = evolve(parents, seen, cfg, of, features, reserved)
        pending_ids = list(elites)
        reservations = [dict(child, type="reserve", mode="research", generation=of, at=at) for child in candidates]
        for reservation in reservations:
            append_event(lines("trials"), reservation)
        trials += len(reservations)
        if reservations and checkpoint is not None:
            checkpoint(lines("trials"))
        for reservation in reservations:
            ident = reservation["id"]
            row = dict(reservation, type="result")
            try:
                row["metrics"] = summarize_book(simulate(panel, Genome(**reservation["genome"]), cfg))
            except ValueError as exc:
                row["error"] = str(exc)
                retire(ident, row["error"])
            append_event(lines("trials"), row)
            research_results.append(row)
            lookup[ident] = row
            pending_ids.append(ident)
        # Keep completed children from an interrupted invocation without evaluating them twice.
        pending_ids.extend(row["id"] for row in research_results if row["generation"] == of
                           and row["id"] not in pending_ids)
        for row in ledger:
            if (row["type"] == "reserve" and row["mode"] == "research" and row["generation"] == of
                    and row["id"] not in lookup):
                retire(row["id"], "interrupted research attempt")
        ranked = rank_trials([lookup[ident] for ident in pending_ids if ident not in graveyard],
                             trials, cfg, research_results)
        ranked_index = {row["id"]: row for row in
                        rank_trials(research_results, trials, cfg, research_results)}
        for ident, slot in list(active.items()):
            if ident in graveyard:
                active.pop(ident)
                continue
            observations = forward_rows(paper, ident, slot["promoted"])
            count = cfg["forward_sessions"]
            slot = dict(slot, settled_sessions=min(len(observations), count))
            active[ident] = slot
            if len(observations) < count:
                continue
            fwd = summarize_book(pd.DataFrame(observations[:count], columns=["return", "turnover"]))
            slot["forward_metrics"] = fwd
            candidate = ranked_index[ident]
            if candidate["trials"] != trials:
                candidate = rank_trials([lookup[ident]], trials, cfg, research_results)[0]
            reason = forward_failure(fwd, cfg)
            if reason is None and not eligible(candidate, cfg):
                reason = "research Sharpe or cumulative DSR below threshold"
            used = next((r for r in attempts if r["id"] == ident), None)
            if used is not None:
                finished = next((row for row in results if row["id"] == ident and row["mode"] == "vault"), None)
                vault_outcomes[ident] = finished or dict(used, error="interrupted; one-shot consumed")
                if not finished or not finished.get("passed"):
                    reason = "vault did not pass"
                active.pop(ident)
            elif reason is None:
                if not vault_available(attempts, ident, now, cfg["vault_monthly_cap"]):
                    slot["status"] = "vault_disabled" if not cfg["vault_monthly_cap"] else "awaiting_vault_budget"
                    continue
                attempt = {"id": ident, "at": at, "type": "reserve", "mode": "vault", "forward": fwd,
                           "window": window, "generation": of}
                append_event(lines("trials"), attempt)
                if checkpoint is not None:
                    checkpoint(lines("trials"))
                attempts.append(attempt)
                trials += 1
                result = dict(attempt, type="result", trials=trials, passed=False)
                try:
                    end = (pd.Timestamp(window["end"]) + pd.Timedelta(days=1)).date().isoformat()
                    vault = load_panel(archive, cfg["symbols"], end)
                    first = int(vault.opens.index.searchsorted(pd.Timestamp(window["start"])))
                    if first >= len(vault.opens) - 1 or first < cfg["train_sessions"] + 5 or (
                        pd.Timestamp(window["end"]) - vault.opens.index[-1]).days > 7:
                        raise ValueError("Incomplete price coverage for frozen vault")
                    result["metrics"] = summarize_book(simulate(vault, Genome(**candidate["genome"]), cfg, first))
                    result.update(rank_trials([dict(result, genome=candidate["genome"])],
                                              trials, cfg, research_results)[0])
                    result["passed"] = eligible(result, cfg)
                except ValueError as exc:
                    result["error"] = str(exc)
                append_event(lines("trials"), result)
                vault_outcomes[ident] = result
                reason = None if result["passed"] else "vault did not pass"
                active.pop(ident)
            if reason is not None:
                retire(ident, reason)
                active.pop(ident, None)
        ranked = [row for row in rank_trials([lookup[row["id"]] for row in ranked], trials, cfg, research_results)
                  if row["id"] not in graveyard]
        if not research_only:
            for row in ranked:
                ident = row["id"]
                if len(active) >= cfg["forward_slots"]:
                    break
                if ident not in active and ident not in vault_outcomes and row["metrics"]["moments"]:
                    active[ident] = {"genome": row["genome"], "promoted": dated, "generation": of,
                                     "settled_sessions": 0, "status": "forward"}
        population = [row["id"] for row in ranked]
        for ident in sorted(set(prev.get("population", [])) | set(population)):
            if ident not in population[:cfg["elites"]] and ident not in active and ident not in vault_outcomes:
                retire(ident, "below the elite cutoff and not selected for forward paper")
        output = {"generation": of, "at": at, "mode": "research_only" if research_only else "paper",
                  "orders_enabled": False, "trials": trials, "window": window, "settings": cfg,
                  "population": population, "leaders": ranked[:cfg["forward_slots"]], "active": active,
                  "vault": vault_outcomes}
        append_event(lines("generations"), output)
        write_json(summary_path, output)
        report = [
            "# Darwin research tournament", "", "Paper only. Historical results do not establish a trading edge.", "",
            f"Generation **{of}** · **{trials}** cumulative research/vault trials · {len(active)} forward books",
            "", "| Genome | Family | Net Sharpe | DSR | Fitness |", "|---|---|---:|---:|---:|",
        ]
        for row in output["leaders"]:
            report.append(f"| {row['id']} | {row['genome']['family']} | {row['metrics']['sharpe']:.3f} | "
                          f"{row['metrics']['dsr'] or 0:.3f} | {row['fitness']:.3f} |")
        if active:
            report.extend(["", "### Forward books", ""])
            for ident, slot in sorted(active.items()):
                report.append(f"- {ident}: {slot['settled_sessions']}/{cfg['forward_sessions']} settled, "
                              f"{slot['status']}")
        report.extend(["", "See trials.jsonl for lineage, generations.jsonl for history, and graveyard.jsonl for retirements."])
        (root / "README.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(f"[darwin] generation {of}: {len(candidates)} new genomes, {trials} cumulative trials, {len(active)} forward")
    return output


def publish_checkpoint(path: Path, ref: str) -> None:
    subprocess.run(["git", "add", "--", str(path), str(path.with_name("protocol.json")),
                    str(DEFAULT_JOURNAL / "vault.json")], cwd=ROOT, check=True)
    subprocess.run(["git", "commit", "-m", "chore(lab): reserve Darwin trials"], cwd=ROOT, check=True)
    subprocess.run(["git", "push", "origin", f"HEAD:refs/heads/{ref}"], cwd=ROOT, check=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, default=DEFAULT_ARCHIVE)
    parser.add_argument("--journal", type=Path, default=DEFAULT_JOURNAL)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--paper", type=Path, default=DEFAULT_PAPER_LEDGER)
    parser.add_argument("--summary", type=Path, default=DEFAULT_SUMMARY)
    parser.add_argument("--research-only", action="store_true", help="local research; disable promotion and vault")
    parser.add_argument("--checkpoint-ref", help="persist trial reservations to this Git branch before evaluating")
    args = parser.parse_args()
    if args.research_only and (args.journal.resolve() == DEFAULT_JOURNAL.resolve()
                               or args.summary.resolve() == DEFAULT_SUMMARY.resolve()):
        parser.error("--research-only requires both a separate --journal and --summary")
    if args.checkpoint_ref and args.journal.resolve() != DEFAULT_JOURNAL.resolve():
        parser.error("--checkpoint-ref requires the repository's default journal")
    run(args.archive, args.journal, args.paper, args.summary, read_config(args.config),
        pd.Timestamp.now(tz="UTC"), research_only=args.research_only,
        checkpoint=(lambda path: publish_checkpoint(path, args.checkpoint_ref)) if args.checkpoint_ref else None)


if __name__ == "__main__":
    main()
