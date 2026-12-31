"""Build the public GitHub Pages site from an allowlist of static assets and feeds."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from shutil import copy, copytree

ROOT = Path(__file__).resolve().parents[1]


def build(root: Path, output: Path) -> None:
    copytree(root / "pages", output)
    (output / "assets").mkdir()
    copy(root / "assets" / "treasure-droid-icon.png", output / "assets")
    copy(root / ".nojekyll", output)
    out_data = output / "data" / "lab"
    out_data.mkdir(parents=True)
    for name in ("paper.json", "darwin.json"):
        path = root / "data" / "lab" / name
        payload = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
        (out_data / name).write_text(json.dumps(payload, allow_nan=False) + "\n", encoding="utf-8")
    path = root / "journal" / "darwin" / "generations.jsonl"
    history = []
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            leaders = row["leaders"]
            best = leaders[0] if leaders else None
            history.append({"generation": row["generation"], "at": row["at"], "trials": row["trials"],
                            "leader": best["genome"]["family"] if best else None,
                            "fitness": best["fitness"] if best else None})
    (out_data / "generations.json").write_text(json.dumps(history, allow_nan=False) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    build(ROOT, args.output)


if __name__ == "__main__":
    main()
