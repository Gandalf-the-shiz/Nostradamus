import json
from pathlib import Path

from build_pages import ROOT, build


def test_pages_only_publishes_lab_feeds_and_safe_placeholders(tmp_path):
    output = tmp_path / "Nostradamus"
    build(ROOT, output)
    assert "Market Research Lab" in (output / "index.html").read_text()
    assert (output / "dashboard.js").is_file()
    assert (output / "sw.js").is_file()
    assert (output / "assets" / "treasure-droid-icon.png").is_file()
    assert not (output / "js" / "rh-app.js").exists()
    assert not (output / "data" / "predictions_v3").exists()
    for name in ("paper", "darwin"):
        source = ROOT / "data" / "lab" / f"{name}.json"
        published = output / "data" / "lab" / source.name
        assert json.loads(published.read_text()) == (json.loads(source.read_text()) if source.is_file() else None)


def test_pages_publishes_compact_generation_history(tmp_path):
    root = tmp_path / "root"
    (root / "pages").mkdir(parents=True)
    (root / "assets").mkdir()
    (root / "assets" / "treasure-droid-icon.png").touch()
    (root / ".nojekyll").touch()
    journal = root / "journal" / "darwin"
    journal.mkdir(parents=True)
    rows = [{"generation": 0, "at": "2026-12-12T22:10:00+00:00", "trials": 24, "leaders": []},
            {"generation": 1, "at": "2026-12-19T22:10:00+00:00", "trials": 44,
             "leaders": [{"genome": {"family": "forest"}, "fitness": 0.25}], "population": ["private-to-journal"]}]
    (journal / "generations.jsonl").write_text("\n".join(map(json.dumps, rows)))
    output = tmp_path / "Nostradamus"
    build(root, output)
    published = output / "data" / "lab"
    assert json.loads((published / "paper.json").read_text()) is None
    assert json.loads((published / "darwin.json").read_text()) is None
    assert json.loads((published / "generations.json").read_text()) == [
        {"generation": 0, "at": rows[0]["at"], "trials": 24, "leader": None, "fitness": None},
        {"generation": 1, "at": rows[1]["at"], "trials": 44, "leader": "forest", "fitness": 0.25},
    ]
